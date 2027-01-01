"""Request trace store, privacy capture, retention and failure tolerance (#141)."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import Settings, get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat, handle_chat_completions
from opengateway.providers.base import BaseProvider, ChatResponse
from opengateway.traces import (
    RetentionPolicy,
    SQLiteTraceStore,
    TraceContext,
    get_trace,
    get_trace_store,
    mask_key,
    reset_observability_state,
    reset_trace_store_cache,
    set_runtime_recording,
)

ROOT_KEY = "sk-root-trace-secret-9876"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
BODY = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "sensitive prompt text"}],
}
ROUTES = [
    {
        "model": "gpt-4o-mini",
        "primary": "openai",
        "input_price_per_1k": 0.002,
        "output_price_per_1k": 0.01,
    },
    {
        "model": "gpt-4o",
        "primary": "openai",
        "fallback": "anthropic",
        "input_price_per_1k": 0.002,
        "output_price_per_1k": 0.01,
    },
    {
        "model": "local-writer",
        "primary": "opengateway.providers.fake",
        "input_price_per_1k": 0.002,
        "output_price_per_1k": 0.01,
    },
]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-upstream-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-upstream-anthropic")
    monkeypatch.setenv("ROUTES_JSON", json.dumps(ROUTES))
    get_settings.cache_clear()
    reset_trace_store_cache()
    reset_observability_state()
    yield
    reset_trace_store_cache()
    reset_observability_state()
    get_settings.cache_clear()


def _refresh() -> None:
    get_settings.cache_clear()
    reset_trace_store_cache()


def _register_provider(
    module_name: str,
    *,
    content: str = "assistant reply",
    tool_calls: list[dict[str, Any]] | None = None,
    chat_error: BaseException | None = None,
    chunks: list[str] | None = None,
) -> None:
    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            if chat_error is not None:
                raise chat_error
            return ChatResponse(
                id="chatcmpl-trace",
                model=request.model,
                content=content,
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                finish_reason="stop",
                tool_calls=tool_calls,
            )

        async def chat_stream(self, request: Any):
            for chunk in chunks or []:
                yield chunk

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    class_name = module_name.rsplit(".", 1)[-1].capitalize() + "Provider"
    setattr(module, class_name, FakeProvider)
    sys.modules[module_name] = module


def _install_fakes(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    import opengateway.providers.openai as openai_mod

    _register_provider("opengateway.providers.fake", **kwargs)
    module = sys.modules["opengateway.providers.fake"]
    fake_cls = next(
        value
        for value in vars(module).values()
        if isinstance(value, type) and issubclass(value, BaseProvider) and value is not BaseProvider
    )
    monkeypatch.setattr(openai_mod, "OpenAIProvider", fake_cls)


def _post(headers: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> Any:
    with TestClient(app) as client:
        return client.post(
            "/v1/chat/completions",
            json=body or BODY,
            headers={**ROOT, **(headers or {})},
        )


# ── Defaults and metadata ───────────────────────────────────────────────────


def test_metadata_recorded_by_default_without_prompt_or_response_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fakes(monkeypatch)
    response = _post(
        headers={
            "X-Request-Id": "trace-default-1",
            "X-OG-Session-Id": "sess-1",
            "X-OG-Project": "project-a",
            "X-OG-Tags": "prod, beta, prod",
        },
        body={
            **BODY,
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "lookup_weather", "parameters": {}},
                }
            ],
        },
    )
    assert response.status_code == 200

    trace = get_trace("trace-default-1")
    assert trace is not None
    assert trace["request_id"] == "trace-default-1"
    assert trace["model"] == "gpt-4o-mini"
    assert trace["provider"] == "openai"
    assert trace["primary_provider"] == "openai"
    assert trace["fallback_used"] is False
    assert trace["key_id"] == "root"
    assert trace["session_id"] == "sess-1"
    assert trace["project"] == "project-a"
    assert trace["tags"] == ["prod", "beta"]
    assert trace["tool_names"] == ["lookup_weather"]
    assert trace["tokens"]["prompt_tokens"] == 10
    assert trace["tokens"]["completion_tokens"] == 5
    assert trace["tokens"]["total_tokens"] == 15
    assert trace["total_tokens"] == 15
    assert trace["cost_usd"] == pytest.approx(0.00007)
    assert trace["status_code"] == 200
    assert trace["outcome"] == "success"
    assert trace["duration_ms"] >= 0
    assert trace["attempts"][0]["provider"] == "openai"
    assert trace["attempts"][0]["outcome"] == "success"
    # Privacy default: no prompt/response/tool text captured.
    assert trace["text_captured"] is False
    assert trace["prompt_text"] is None
    assert trace["response_text"] is None
    assert trace["tool_text"] is None
    assert "sensitive prompt text" not in json.dumps(trace)
    assert "assistant reply" not in json.dumps(trace)


def test_authenticating_key_is_masked_in_stored_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch)
    response = _post(headers={"X-Request-Id": "trace-mask-1"})
    assert response.status_code == 200
    trace = get_trace("trace-mask-1")
    assert trace is not None
    assert trace["key_masked"] == mask_key(ROOT_KEY)
    assert ROOT_KEY not in json.dumps(trace)
    assert trace["key_masked"] != ROOT_KEY
    assert trace["key_masked"].startswith("sk-roo")
    assert trace["key_masked"].endswith("9876")


# ── Text opt-in ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("env_enabled", "header", "expect_text"),
    [
        ("false", True, False),
        ("true", False, False),
        ("true", True, True),
    ],
)
def test_text_capture_requires_env_and_request_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    env_enabled: str,
    header: bool,
    expect_text: bool,
) -> None:
    _install_fakes(monkeypatch, content="captured response body")
    monkeypatch.setenv("TRACE_CAPTURE_TEXT", env_enabled)
    _refresh()
    headers = {"X-Request-Id": "trace-text-1"}
    if header:
        headers["X-OG-Trace-Text"] = "true"
    response = _post(headers=headers)
    assert response.status_code == 200
    trace = get_trace("trace-text-1")
    assert trace is not None
    assert trace["text_captured"] is expect_text
    if expect_text:
        assert "sensitive prompt text" in trace["prompt_text"]
        assert trace["response_text"] == "captured response body"
    else:
        assert trace["prompt_text"] is None
        assert trace["response_text"] is None


def test_text_capture_on_streaming_response(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setenv("TRACE_CAPTURE_TEXT", "true")
    _refresh()
    chunk = json.dumps(
        {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "hello stream"}, "finish_reason": None}],
        }
    )
    usage_chunk = json.dumps(
        {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }
    )
    _install_fakes(monkeypatch, chunks=[chunk, usage_chunk])
    response = _post(
        headers={"X-Request-Id": "trace-stream-text", "X-OG-Trace-Text": "true"},
        body={**BODY, "stream": True},
    )
    assert response.status_code == 200
    trace = get_trace("trace-stream-text")
    assert trace is not None
    assert trace["stream"] is True
    assert trace["outcome"] == "success"
    assert trace["tokens"]["total_tokens"] == 6
    assert trace["response_text"] == "hello stream"
    assert trace["prompt_text"] is not None


# ── Opt-out and kill switch / toggle ────────────────────────────────────────


def test_per_request_opt_out_skips_all_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setenv("TRACE_CAPTURE_TEXT", "true")
    _refresh()
    response = _post(
        headers={
            "X-Request-Id": "trace-optout-1",
            "X-OG-Trace": "false",
            "X-OG-Trace-Text": "true",
        }
    )
    assert response.status_code == 200
    assert get_trace("trace-optout-1") is None


def test_global_env_kill_switch_disables_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setenv("TRACE_ENABLED", "false")
    _refresh()
    response = _post(headers={"X-Request-Id": "trace-killed-1"})
    assert response.status_code == 200
    assert get_trace("trace-killed-1") is None
    with TestClient(app) as client:
        status = client.get("/observability/status", headers=ROOT)
    assert status.status_code == 200
    payload = status.json()
    assert payload["state"] == "disabled"
    assert payload["recording"] is False
    assert payload["pinned"] is True


def test_runtime_toggle_when_unpinned_and_refused_when_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fakes(monkeypatch)
    with TestClient(app) as client:
        status = client.get("/observability/status", headers=ROOT).json()
        assert status["state"] == "ok"
        assert status["pinned"] is False

        disabled = client.post(
            "/observability/trace-recording", json={"enabled": False}, headers=ROOT
        )
        assert disabled.status_code == 200
        assert disabled.json()["state"] == "disabled"
        response = client.post(
            "/v1/chat/completions", json=BODY, headers={**ROOT, "X-Request-Id": "trace-off-1"}
        )
        assert response.status_code == 200
        assert get_trace("trace-off-1") is None

        enabled = client.post(
            "/observability/trace-recording", json={"enabled": True}, headers=ROOT
        )
        assert enabled.status_code == 200
        assert enabled.json()["state"] == "ok"

    monkeypatch.setenv("TRACE_ENABLED", "false")
    _refresh()
    assert set_runtime_recording(True) is False
    with TestClient(app) as client:
        refused = client.post(
            "/observability/trace-recording", json={"enabled": True}, headers=ROOT
        )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "setting_pinned"


# ── Lookup, listing, sessions, failures and fallbacks ───────────────────────


def test_lookup_list_session_view_and_failed_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch)
    ok = _post(
        headers={"X-Request-Id": "trace-ok-1", "X-OG-Session-Id": "sess-view"},
    )
    assert ok.status_code == 200
    failed = _post(
        headers={"X-Request-Id": "trace-fail-1", "X-OG-Session-Id": "sess-view"},
        body={"model": "totally-unknown-model", "messages": [{"role": "user", "content": "x"}]},
    )
    assert failed.status_code == 404

    with TestClient(app) as client:
        detail = client.get("/observability/traces/trace-fail-1", headers=ROOT)
        recent = client.get("/observability/traces?limit=10", headers=ROOT)
        session = client.get("/observability/sessions/sess-view", headers=ROOT)
        missing = client.get("/observability/traces/nope", headers=ROOT)

    assert detail.status_code == 200
    failed_trace = detail.json()
    assert failed_trace["outcome"] == "error"
    assert failed_trace["status_code"] == 404
    assert failed_trace["error_code"] == "model_not_found"
    assert failed_trace["model"] == "totally-unknown-model"

    listed = recent.json()
    assert listed["count"] == 2
    ids = [item["request_id"] for item in listed["traces"]]
    assert ids == ["trace-fail-1", "trace-ok-1"]
    assert "prompt_text" not in listed["traces"][0]

    grouped = session.json()
    assert grouped["session_id"] == "sess-view"
    assert grouped["count"] == 2
    assert {item["request_id"] for item in grouped["traces"]} == {
        "trace-ok-1",
        "trace-fail-1",
    }

    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"

    with TestClient(app) as client:
        denied = client.get("/observability/traces/trace-ok-1")
    assert denied.status_code == 401


def test_failed_fallback_records_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    primary_exc = httpx.HTTPStatusError(
        "unavailable", request=request, response=httpx.Response(503, request=request)
    )

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_exc

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-fb",
                model=request.model,
                content="fallback answer",
                usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                finish_reason="stop",
            )

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    response = _post(
        headers={"X-Request-Id": "trace-fallback-1"},
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    trace = get_trace("trace-fallback-1")
    assert trace is not None
    assert trace["outcome"] == "success"
    assert trace["provider"] == "anthropic"
    assert trace["primary_provider"] == "openai"
    assert trace["fallback_used"] is True
    assert [a["provider"] for a in trace["attempts"]] == ["openai", "anthropic"]
    assert [a["outcome"] for a in trace["attempts"]] == ["error", "success"]
    assert "error" in trace["attempts"][0]


def test_failed_request_records_error_code_and_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _refresh()
    response = _post(headers={"X-Request-Id": "trace-upstream-fail-1"})
    assert response.status_code == 503
    trace = get_trace("trace-upstream-fail-1")
    assert trace is not None
    assert trace["outcome"] == "error"
    assert trace["status_code"] == 503
    assert trace["error_code"] == "provider_not_configured"


def test_mojo_bridge_records_trace_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_provider("opengateway.providers.fake")
    body = {**BODY, "model": "local-writer"}
    envelope = handle_chat_completions(
        json.dumps(body),
        f"Bearer {ROOT_KEY}",
        None,
        "bridge-trace-1",
        None,
        "true",
        "bridge-sess",
        "bridge-proj",
        "a,b",
    )
    assert envelope["status"] == 200
    trace = get_trace("bridge-trace-1")
    assert trace is not None
    assert trace["model"] == "local-writer"
    assert trace["provider"] == "fake"
    assert trace["session_id"] == "bridge-sess"
    assert trace["project"] == "bridge-proj"
    assert trace["tags"] == ["a", "b"]
    assert trace["key_masked"] == mask_key(ROOT_KEY)
    assert trace["prompt_text"] is None
    assert trace["response_text"] is None


def test_mojo_bridge_opt_out_and_env_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_provider("opengateway.providers.fake")
    body = {**BODY, "model": "local-writer"}
    envelope = handle_chat_completions(
        json.dumps(body),
        f"Bearer {ROOT_KEY}",
        None,
        "bridge-optout-1",
        "false",
    )
    assert envelope["status"] == 200
    assert get_trace("bridge-optout-1") is None

    monkeypatch.setenv("TRACE_ENABLED", "false")
    _refresh()
    envelope = handle_chat(
        body={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        authorization=f"Bearer {ROOT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200


def test_mojo_bridge_text_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACE_CAPTURE_TEXT", "true")
    _refresh()
    _register_provider("opengateway.providers.fake", content="bridge reply")
    body = {**BODY, "model": "local-writer"}
    envelope = handle_chat_completions(
        json.dumps(body),
        f"Bearer {ROOT_KEY}",
        None,
        "bridge-text-1",
        None,
        "true",
    )
    assert envelope["status"] == 200
    trace = get_trace("bridge-text-1")
    assert trace is not None
    assert trace["text_captured"] is True
    assert "sensitive prompt text" in trace["prompt_text"]
    assert trace["response_text"] == "bridge reply"


# ── Retention ───────────────────────────────────────────────────────────────


def _record(request_id: str, created_at: float, blob: str = "x") -> dict[str, Any]:
    return {
        "request_id": request_id,
        "started_at": created_at,
        "timestamp": "2026-01-01T00:00:00+00:00",
        "session_id": "s",
        "model": "m",
        "provider": "openai",
        "key_id": "root",
        "status_code": 200,
        "error_code": None,
        "outcome": "success",
        "blob": blob,
    }


def test_retention_sweep_enforces_age(tmp_path: Any) -> None:
    store = SQLiteTraceStore(
        str(tmp_path / "traces.sqlite3"),
        RetentionPolicy(max_age_days=30, max_bytes=1024 * 1024, max_count=None),
    )
    now = 2_000_000_000.0
    store.insert(_record("old", now - 31 * 86400))
    store.insert(_record("fresh", now - 1 * 86400))
    assert store.sweep(now=now) == 1
    assert store.get("old") is None
    assert store.get("fresh") is not None


def test_retention_sweep_enforces_count_oldest_first(tmp_path: Any) -> None:
    store = SQLiteTraceStore(
        str(tmp_path / "traces.sqlite3"),
        RetentionPolicy(max_age_days=30, max_bytes=1024 * 1024, max_count=2),
    )
    now = 2_000_000_000.0
    for i in range(4):
        store.insert(_record(f"r{i}", now - 100 + i))
    assert store.sweep(now=now) == 2
    assert store.get("r0") is None
    assert store.get("r1") is None
    assert store.get("r2") is not None
    assert store.get("r3") is not None


def test_retention_sweep_enforces_bytes_oldest_first(tmp_path: Any) -> None:
    probe = SQLiteTraceStore(str(tmp_path / "probe.sqlite3"), RetentionPolicy())
    probe.insert(_record("probe", 1.0, blob="x" * 100))
    one_size = probe.stats()["bytes"]
    probe.close()

    store = SQLiteTraceStore(
        str(tmp_path / "traces.sqlite3"),
        RetentionPolicy(max_age_days=30, max_bytes=one_size * 2 + one_size // 2, max_count=None),
    )
    now = 2_000_000_000.0
    for i in range(4):
        store.insert(_record(f"b{i}", now - 100 + i, blob="x" * 100))
    assert store.sweep(now=now) >= 2
    remaining = [store.get(f"b{i}") for i in range(4)]
    assert remaining[0] is None
    assert remaining[1] is None
    assert remaining[3] is not None
    assert store.stats()["bytes"] <= one_size * 2 + one_size // 2


def test_retention_sweeper_runs_on_record_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setenv("TRACE_DB_PATH", str(tmp_path / "traces.sqlite3"))
    monkeypatch.setenv("TRACE_RETENTION_MAX_COUNT", "1")
    monkeypatch.setenv("TRACE_SWEEP_INTERVAL_SECONDS", "0")
    _refresh()
    assert _post(headers={"X-Request-Id": "sweep-1"}).status_code == 200
    assert _post(headers={"X-Request-Id": "sweep-2"}).status_code == 200
    assert get_trace("sweep-1") is None
    assert get_trace("sweep-2") is not None


# ── Failure tolerance and status ────────────────────────────────────────────


def test_storage_failure_never_fails_model_request_and_marks_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fakes(monkeypatch)

    class BrokenStore:
        kind = "broken"

        def insert(self, record: Any) -> None:
            raise RuntimeError("disk full")

        def get(self, request_id: str) -> Any:
            raise RuntimeError("disk full")

        def list_recent(self, **kwargs: Any) -> Any:
            raise RuntimeError("disk full")

        def list_by_session(self, session_id: str, **kwargs: Any) -> Any:
            raise RuntimeError("disk full")

        def sweep(self, now: float | None = None) -> int:
            raise RuntimeError("disk full")

        def close(self) -> None:
            return None

    monkeypatch.setattr("opengateway.traces.get_trace_store", lambda settings=None: BrokenStore())

    response = _post(headers={"X-Request-Id": "trace-failure-1"})
    assert response.status_code == 200

    with TestClient(app) as client:
        status = client.get("/observability/status", headers=ROOT)
    assert status.status_code == 200
    payload = status.json()
    assert payload["state"] == "degraded"
    assert payload["recording"] is True
    assert payload["last_error"] == "RuntimeError"
    assert "disk full" not in payload["last_error"]


def test_trace_store_selection_prefers_postgres_when_database_url_set() -> None:
    from opengateway.traces import _backend_kind

    assert _backend_kind(Settings(database_url="postgresql://localhost/og")) == "postgres"
    assert _backend_kind(Settings(database_url=None)) == "sqlite"


def test_observability_status_and_default_store(tmp_path: Any) -> None:
    path = tmp_path / "custom.sqlite3"
    assert get_settings().trace_enabled is None
    store = get_trace_store(Settings(trace_db_path=str(path)))
    assert store.kind == "sqlite"
    assert path.exists()
    assert mask_key("sk-og-1234567890abcdef") == "sk-og-...cdef"
    assert mask_key("short") == "****"


def test_trace_context_opt_out_does_not_construct_active_capture() -> None:
    ctx = TraceContext(
        request_id="x",
        headers={"x-og-trace": "false", "x-og-trace-text": "true"},
        key_id="root",
        authorization="Bearer secret",
    )
    assert ctx.active is False
    ctx.take_request(BODY)
    ctx.finish_success()
    assert ctx.submit() is False
