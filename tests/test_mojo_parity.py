"""Mojo ↔ FastAPI route, header, body and error-surface parity contract.

These tests exercise the same Python bridge entry points that
``opengateway/mojo/main.mojo`` calls (``GatewayRoutes``), plus a mirror of
the Mojo route classifier. They do not require compiling Mojo, so they run
in the blocking Python CI matrix and fail when a FastAPI route, method or
error envelope is not reachable through Mojo.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.errors import openai_error_body  # noqa: F401  (documented contract)
from opengateway.gemini_files import reset_gemini_file_store
from opengateway.main import app
from opengateway.mojo_bridge import (
    handle_chat_completions_mojo,
    handle_dashboard_request_mojo,
    handle_http_request_mojo,
    handle_limits,
)

ROOT_KEY = "sk-root-parity-9876-strong"
PARITY_ID = "parity-req"

ROUTE_NOT_FOUND = "not_found"
ROUTE_HEALTH = "health"
ROUTE_METRICS = "metrics"
ROUTE_CHAT = "chat"
ROUTE_LIMITS = "limits"
ROUTE_DIALECT = "dialect"
ROUTE_FASTAPI = "fastapi"

_DIALECT_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}

# Literals the Mojo classifier must contain for the Python mirror below.
_MOJO_ROUTE_LITERALS = (
    "/health",
    "/metrics",
    "/v1/chat/completions",
    "/v1/limits",
    "/v1/responses",
    "/v1/messages",
    "/v1/models",
    "/upload/",
    "/v1/files",
    "/dashboard",
    "/admin/v1",
    "/observability",
    "/scim/v2",
    "/v1/alerts",
    "/v1/routers/",
    "/openapi.json",
    "/docs",
    "/redoc",
)


def _classify_path(url: str) -> str:
    """Python mirror of ``opengateway/mojo/routes.mojo::classify_path``."""
    path = url.split("?", 1)[0]

    def pref(base: str) -> bool:
        return path == base or path.startswith(base + "/")

    if path == "/health":
        return ROUTE_HEALTH
    if path == "/metrics":
        return ROUTE_METRICS
    if path == "/v1/chat/completions":
        return ROUTE_CHAT
    if path == "/v1/limits":
        return ROUTE_LIMITS
    if path == "/v1/responses" or path.startswith("/v1/responses/"):
        return ROUTE_DIALECT
    if path == "/v1/messages" or path.startswith("/v1/messages/"):
        return ROUTE_DIALECT
    if path == "/v1/models" or path.startswith("/v1/models/"):
        return ROUTE_DIALECT
    if path.startswith("/upload/"):
        return ROUTE_DIALECT
    if path == "/v1/files" or path.startswith("/v1/files/"):
        return ROUTE_DIALECT
    for base in ("/dashboard", "/admin/v1", "/observability", "/scim/v2", "/v1/alerts"):
        if pref(base):
            return ROUTE_FASTAPI
    if path.startswith("/v1/routers/"):
        return ROUTE_FASTAPI
    if path in {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}:
        return ROUTE_FASTAPI
    return ROUTE_NOT_FOUND


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_gemini_file_store()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_gemini_file_store()


def _mojo_string(raw: bytes) -> str:
    """Simulate flare ``Request.text()``: each byte becomes U+00xx."""
    return raw.decode("latin-1")


def _envelope_response(envelope: dict[str, Any]) -> tuple[int, str, dict[str, str]]:
    status = int(envelope["status"])
    headers = {str(k).lower(): str(v) for k, v in envelope.get("headers", [])}
    if envelope.get("raw"):
        return status, str(envelope.get("body", "")), headers
    headers.setdefault("content-type", "application/json")
    return status, str(envelope.get("body", "")), headers


def _mojo_dispatch(
    method: str,
    url: str,
    raw_body: bytes,
    headers: dict[str, str],
) -> tuple[int, str, dict[str, str]] | None:
    """Mirror ``GatewayRoutes._dispatch`` using the real bridge handlers."""
    lowered = {key.lower(): value for key, value in headers.items()}
    lowered.setdefault("x-request-id", PARITY_ID)
    rid = lowered["x-request-id"]
    body_text = _mojo_string(raw_body)
    route = _classify_path(url)

    if route == ROUTE_HEALTH and method == "GET":
        return 200, '{"status":"ok"}', {"content-type": "application/json"}
    if route == ROUTE_METRICS:
        # Native flare exposition differs by design; status/content-type are
        # covered by test_fastapi_metrics + the Mojo build/tests.
        return None
    if route == ROUTE_CHAT and method == "POST":
        envelope = handle_chat_completions_mojo(
            body_text,
            lowered.get("authorization"),
            lowered.get("x-og-fidelity"),
            rid,
            lowered.get("x-og-trace"),
            lowered.get("x-og-trace-text"),
            lowered.get("x-og-session-id"),
            lowered.get("x-og-project"),
            lowered.get("x-og-tags"),
            lowered.get("x-og-provider"),
            lowered.get("x-og-provider-order"),
            lowered.get("x-og-max-attempts"),
            lowered.get("content-type") or "",
            lowered.get("content-encoding"),
        )
        return _envelope_response(envelope)
    if route == ROUTE_LIMITS and method == "GET":
        return _envelope_response(handle_limits(lowered.get("authorization")))
    if route == ROUTE_DIALECT and method in _DIALECT_METHODS:
        envelope = handle_http_request_mojo(
            method,
            url,
            body_text,
            lowered.get("authorization"),
            lowered.get("x-api-key"),
            lowered.get("x-goog-api-key"),
            lowered.get("anthropic-version"),
            lowered.get("anthropic-beta"),
            lowered.get("x-og-fidelity"),
            lowered.get("content-type") or "",
            rid,
            lowered.get("x-og-trace"),
            lowered.get("x-og-trace-text"),
            lowered.get("x-og-session-id"),
            lowered.get("x-og-project"),
            lowered.get("x-og-tags"),
            lowered.get("x-og-provider"),
            lowered.get("x-og-provider-order"),
            lowered.get("x-og-max-attempts"),
            lowered.get("x-goog-upload-file-name"),
            lowered.get("content-encoding"),
        )
        return _envelope_response(envelope)
    envelope = handle_dashboard_request_mojo(
        method,
        url,
        body_text,
        lowered.get("authorization"),
        lowered.get("x-og-session"),
        lowered.get("content-type") or "",
        rid,
        lowered.get("accept"),
        lowered.get("x-og-ingest-token"),
        lowered.get("x-goog-api-key"),
        lowered.get("host"),
        lowered.get("x-forwarded-proto"),
        lowered.get("content-encoding"),
    )
    return _envelope_response(envelope)


def _sample_path(path: str) -> str:
    replacements = {
        "{model_id:path}": "foo",
        "{name:path}": "files/foo",
        "{rest:path}": "foo",
        "{router_id:path}": "r1",
        "{asset_path:path}": "app.js",
        "{request_id}": "req1",
        "{session_id}": "sess1",
        "{user_id}": "u1",
        "{invite_id}": "inv1",
        "{assignment_id}": "a1",
        "{workspace_id}": "ws1",
        "{key_id}": "k1",
        "{admin_key_id}": "ak1",
        "{identity_id}": "id1",
        "{token_id}": "t1",
        "{budget_id}": "b1",
        "{channel_id}": "c1",
        "{delivery_id}": "d1",
        "{strategy_id}": "s1",
        "{alert_id}": "al1",
        "{group_id}": "g1",
        "{name}": "openai",
    }
    out = path
    for key, value in replacements.items():
        out = out.replace(key, value)
    return out


def _normalize_json(method: str, path: str, payload: Any) -> Any:
    if method == "POST" and path == "/admin/v1/device/codes" and isinstance(payload, dict):
        cleaned = dict(payload)
        for key in ("device_code", "user_code", "verification_uri", "verification_uri_complete"):
            cleaned.pop(key, None)
        return cleaned
    return payload


def _compare(method: str, path: str, headers: dict[str, str], body: bytes) -> str | None:
    client = TestClient(app, raise_server_exceptions=False)
    fast = client.request(method, path, content=body, headers=headers)
    fast_headers = {key.lower(): value for key, value in fast.headers.items()}
    sim = _mojo_dispatch(method, path, body, headers)
    if sim is None:
        return None
    mojo_status, mojo_body, mojo_headers = sim
    if mojo_status != fast.status_code:
        return f"status {mojo_status} != {fast.status_code}"
    fast_type = fast_headers.get("content-type", "")
    mojo_type = mojo_headers.get("content-type", "")
    if "application/json" in fast_type:
        if "application/json" not in mojo_type:
            return f"content-type {mojo_type!r} != {fast_type!r}"
        if method != "HEAD":
            try:
                fast_json = json.loads(fast.text) if fast.text else None
                mojo_json = json.loads(mojo_body) if mojo_body else None
            except json.JSONDecodeError as exc:
                return f"invalid JSON: {exc}"
            fast_json = _normalize_json(method, path, fast_json)
            mojo_json = _normalize_json(method, path, mojo_json)
            if fast_json != mojo_json:
                return f"json {mojo_json!r} != {fast_json!r}"
    elif fast_type != mojo_type:
        return f"content-type {mojo_type!r} != {fast_type!r}"
    for hdr in ("x-og-error-code", "x-should-retry"):
        if fast_headers.get(hdr) != mojo_headers.get(hdr):
            return f"{hdr}: {mojo_headers.get(hdr)!r} != {fast_headers.get(hdr)!r}"
    return None


# ── Route table drift guards ────────────────────────────────────────────────


def test_every_fastapi_route_is_owned_by_a_mojo_category() -> None:
    unclassified: list[str] = []
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue
        sample = _sample_path(path)
        if _classify_path(sample) == ROUTE_NOT_FOUND:
            unclassified.append(f"{sorted(methods)} {path}")
    assert unclassified == [], "FastAPI routes missing from Mojo classifier: " + ", ".join(
        unclassified
    )


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_mojo_routes_source_contains_classifier_literals() -> None:
    source = (REPO_ROOT / "opengateway/mojo/routes.mojo").read_text(encoding="utf-8")
    missing = [literal for literal in _MOJO_ROUTE_LITERALS if f'"{literal}"' not in source]
    assert missing == []


def test_mojo_main_wires_required_headers_and_middleware() -> None:
    source = (REPO_ROOT / "opengateway/mojo/main.mojo").read_text(encoding="utf-8")
    required = (
        'req.headers.get("x-og-max-attempts")',
        'req.headers.get("x-goog-upload-file-name")',
        'req.headers.get("x-og-ingest-token")',
        'req.headers.get("x-forwarded-proto")',
        'req.headers.get("host")',
        "handle_chat_completions_mojo",
        "handle_http_request_mojo",
        "handle_dashboard_request_mojo",
        "ENABLE_METRICS",
    )
    missing = [token for token in required if token not in source]
    assert missing == []
    # GatewayRoutes must sit inside the middleware stack, not outside it.
    assert "Metrics[" in source
    assert "RateLimit[StructuredLogger[Compress[GatewayRoutes]]]" in source


# ── Full route/method surface parity (unauthenticated) ──────────────────────


def test_all_fastapi_routes_and_methods_match_mojo_dispatch() -> None:
    cases: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path:
            continue
        sample = _sample_path(path)
        if sample == "/metrics":
            continue
        for method in sorted(methods):
            if (method, sample) not in seen:
                seen.add((method, sample))
                cases.append((method, sample))

    edge_paths = [
        "/health",
        "/metrics",
        "/v1/chat/completions",
        "/v1/limits",
        "/v1/models",
        "/v1/models/foo",
        "/v1/models/foo:generateContent",
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/messages/foo",
        "/v1/responses",
        "/v1/responses/foo",
        "/upload/v1/files",
        "/upload/foo",
        "/v1/files",
        "/v1/files/foo",
    ]
    for path in edge_paths:
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            if (method, path) not in seen:
                seen.add((method, path))
                cases.append((method, path))

    headers = {"x-request-id": PARITY_ID, "host": "testserver"}
    failures: list[str] = []
    for method, path in cases:
        problem = _compare(method, path, headers, b"{}")
        if problem is not None:
            failures.append(f"{method} {path}: {problem}")
    assert failures == []


# ── Authenticated dialect / hot-path parity ─────────────────────────────────


@pytest.mark.parametrize(
    ("method", "path", "headers", "body"),
    [
        ("GET", "/v1/limits", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
        ("GET", "/v1/models", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
        (
            "GET",
            "/v1/models?include_unavailable=true",
            {"authorization": f"Bearer {ROOT_KEY}"},
            b"{}",
        ),
        ("GET", "/v1/models/gpt-4o-mini", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
        ("GET", "/v1/models/gpt-4o-mini", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("GET", "/v1/models/gpt-4o:generateContent", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("PUT", "/v1/models/gpt-4o", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("POST", "/v1/models", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("GET", "/v1/files", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("GET", "/upload/v1beta/files", {"x-goog-api-key": ROOT_KEY}, b"{}"),
        ("GET", "/v1/messages/count_tokens", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
        ("POST", "/v1/messages/foo", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
        (
            "POST",
            "/v1/messages",
            {"authorization": f"Bearer {ROOT_KEY}", "anthropic-version": "2023-06-01"},
            b"{}",
        ),
        (
            "POST",
            "/v1/messages/count_tokens",
            {"authorization": f"Bearer {ROOT_KEY}", "anthropic-version": "2026-10-21"},
            b'{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}',
        ),
        (
            "POST",
            "/v1/responses",
            {"authorization": f"Bearer {ROOT_KEY}"},
            b"{}",
        ),
        ("POST", "/v1/limits", {"authorization": f"Bearer {ROOT_KEY}"}, b"{}"),
    ],
)
def test_authenticated_dialect_and_hot_path_parity(
    method: str, path: str, headers: dict[str, str], body: bytes
) -> None:
    full_headers = {**headers, "x-request-id": PARITY_ID, "host": "testserver"}
    problem = _compare(method, path, full_headers, body)
    assert problem is None, f"{method} {path}: {problem}"


# ── Body transport: binary upload and UTF-8 ─────────────────────────────────


def _multipart(metadata: dict[str, Any], data: bytes, mime: str) -> tuple[bytes, str]:
    boundary = "ogparityboundary"
    body = (
        f"--{boundary}\r\nContent-Type: application/json\r\n\r\n".encode()
        + json.dumps(metadata).encode()
        + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return body, f"multipart/related; boundary={boundary}"


def test_binary_upload_is_lossless_through_mojo_latin1_transport() -> None:
    payload = b"\x00\x01\x02\xff\xfe\x80binary\r\n\x00end"
    body, content_type = _multipart(
        {"file": {"displayName": "blob.bin", "mimeType": "application/octet-stream"}},
        payload,
        "application/octet-stream",
    )
    headers = {"x-goog-api-key": ROOT_KEY, "content-type": content_type}

    with TestClient(app) as client:
        fast = client.post(
            "/upload/v1beta/files?uploadType=multipart",
            content=body,
            headers={**headers, "x-request-id": PARITY_ID},
        )
    assert fast.status_code == 200, fast.text
    assert fast.json()["file"]["sizeBytes"] == str(len(payload))
    from opengateway.gemini_files import _files

    fast_file = next(iter(_files.values()))
    assert fast_file.data == payload

    reset_gemini_file_store()
    envelope = handle_http_request_mojo(
        "POST",
        "/upload/v1beta/files?uploadType=multipart",
        _mojo_string(body),
        None,
        None,
        ROOT_KEY,
        None,
        None,
        None,
        content_type,
        PARITY_ID,
    )
    assert envelope["status"] == 200, envelope["body"]
    assert json.loads(envelope["body"])["file"]["sizeBytes"] == str(len(payload))
    mojo_file = next(iter(_files.values()))
    assert mojo_file.data == payload


def test_mojo_chat_transport_preserves_utf8_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.dialect_utils import configure_route, install_fake_provider

    module = "opengateway.providers.fake_unicode"
    received = install_fake_provider(monkeypatch, module, content="ok")
    configure_route(monkeypatch, model="unicode-model", module_name=module)
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "unicode-model", "primary": "opengateway.providers.fake_unicode"}]),
    )
    get_settings.cache_clear()

    raw = json.dumps(
        {
            "model": "unicode-model",
            "messages": [{"role": "user", "content": "café ☃ 日本語"}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    envelope = handle_chat_completions_mojo(
        _mojo_string(raw),
        f"Bearer {ROOT_KEY}",
        None,
        PARITY_ID,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    assert envelope["status"] == 200, envelope["body"]
    assert received[0].messages[0]["content"] == "café ☃ 日本語"


# ── Workspace credential scoping and streaming preflight ────────────────────


def test_bridge_chat_threads_workspace_id_to_credential_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.mojo_bridge import chat as chat_mod
    from opengateway.mojo_bridge import handle_chat
    from opengateway.mojo_bridge.auth import AuthResult

    captured: dict[str, Any] = {}

    def fake_auth(_authorization: str | None) -> AuthResult:
        return AuthResult(
            key_id="vk_ws",
            name="ws-key",
            is_admin=False,
            models=None,
            max_budget=None,
            budget_used=0.0,
            tpm_limit=None,
            rpm_limit=None,
            workspace_id="ws-a",
        )

    async def fake_chat_with_fallback(
        body: dict[str, Any], **kwargs: Any
    ) -> tuple[dict[str, Any], str]:
        captured.update(kwargs)
        return (
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
            "opengateway.providers.openai",
        )

    monkeypatch.setattr("opengateway.mojo_bridge.authenticate_authorization", fake_auth)
    monkeypatch.setattr(chat_mod, "authenticate_authorization", fake_auth)
    monkeypatch.setattr(chat_mod, "chat_with_fallback", fake_chat_with_fallback)
    envelope = handle_chat(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        "Bearer sk-anything",
        "opengateway.providers.openai",
    )
    assert envelope["status"] == 200, envelope["body"]
    assert captured["workspace_id"] == "ws-a"


def test_stream_preflight_checks_only_primary_with_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.mojo_bridge import stream as stream_mod
    from opengateway.mojo_bridge.auth import AuthResult

    calls: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        stream_mod,
        "authenticate_authorization",
        lambda _auth: AuthResult(
            key_id="vk_ws",
            name="ws-key",
            is_admin=False,
            models=None,
            max_budget=None,
            budget_used=0.0,
            tpm_limit=None,
            rpm_limit=None,
            workspace_id="ws-a",
        ),
    )
    monkeypatch.setattr(
        "opengateway.mojo_bridge.routing._provider_requires_credential",
        lambda _module: True,
    )

    def fake_preflight(module: str, *, workspace_id: str | None = None) -> str | None:
        calls.append((module, workspace_id))
        if module == "opengateway.providers.fallback":
            return None
        return "key"

    monkeypatch.setattr(
        "opengateway.mojo_bridge.routing.preflight_provider_credential", fake_preflight
    )
    monkeypatch.setattr(stream_mod, "_load_provider_class", lambda _module: object)
    monkeypatch.setattr(stream_mod, "resolve_model", lambda *a, **k: _FakeResolved())
    monkeypatch.setattr(stream_mod, "resolve_route", lambda *a, **k: (None, "openai"))
    monkeypatch.setattr(stream_mod, "evaluate_request", lambda *a, **k: _FakeEvaluation())
    monkeypatch.setattr(stream_mod, "acquire_concurrency", lambda *a, **k: None)
    monkeypatch.setattr(stream_mod, "capabilities_for", lambda *a, **k: {})
    monkeypatch.setattr(
        stream_mod,
        "negotiate_request",
        lambda body, *a, **k: _FakeNegotiation(body),
    )
    monkeypatch.setattr(stream_mod, "_enforce_model_access", lambda *a, **k: None)
    monkeypatch.setattr(stream_mod, "_enforce_budget", lambda *a, **k: None)
    monkeypatch.setattr(stream_mod, "_enforce_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(stream_mod.StreamHandle, "start", lambda self: None)
    monkeypatch.setattr(stream_mod.StreamHandle, "wait_until_started", lambda self, timeout: None)

    handle = stream_mod.start_streaming_chat(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        "Bearer sk-anything",
        "opengateway.providers.primary",
    )
    assert handle["status"] == 200
    assert calls == [("opengateway.providers.primary", "ws-a")]


class _FakeTarget:
    def __init__(self, module: str) -> None:
        self.module = module


class _FakeResolved:
    targets = [
        _FakeTarget("opengateway.providers.primary"),
        _FakeTarget("opengateway.providers.fallback"),
    ]
    selected_model = "gpt-4o-mini"
    entry = None


class _FakeEvaluation:
    headers: dict[str, str] = {}
    applicable_budgets: tuple[Any, ...] = ()
    reservation_id: str | None = None


class _FakeNegotiation:
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def headers(self) -> dict[str, str]:
        return {}


# ── Management ASGI bridge: Host/scheme and headers ──────────────────────────


def test_dashboard_bridge_uses_forwarded_host_and_scheme() -> None:
    envelope = handle_dashboard_request_mojo(
        "POST",
        "/admin/v1/device/codes",
        _mojo_string(b"{}"),
        None,
        None,
        "application/json",
        PARITY_ID,
        None,
        None,
        None,
        "gateway.example.com",
        "https",
    )
    assert envelope["status"] == 201, envelope["body"]
    payload = json.loads(envelope["body"])
    assert payload["verification_uri"] == "https://gateway.example.com/admin/v1/device/verify"
    assert payload["verification_uri_complete"].startswith(
        "https://gateway.example.com/admin/v1/device/verify?user_code="
    )


def test_otlp_ingest_token_header_reaches_asgi_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACE_INGEST_TOKEN", "og-ingest-secret")
    monkeypatch.setenv("TRACE_ENABLED", "true")
    get_settings.cache_clear()
    payload = {"resourceSpans": []}
    envelope = handle_dashboard_request_mojo(
        "POST",
        "/observability/v1/traces",
        _mojo_string(json.dumps(payload).encode()),
        None,
        None,
        "application/json",
        PARITY_ID,
        "application/json",
        "og-ingest-secret",
    )
    assert envelope["status"] == 200, envelope["body"]
    assert json.loads(envelope["body"])["accepted"] == 0
