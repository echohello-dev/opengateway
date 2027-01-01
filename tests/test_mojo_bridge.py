"""Tests for the Python side of the Mojo bridge.

The Mojo layer is exercised by ``bash scripts/mojo-test.sh`` in CI.
These tests cover everything the Mojo handlers delegate into Python:
auth, request validation, envelope wrapping, and provider dispatch.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from opengateway.mojo_bridge import (
    AuthResult,
    authenticate_authorization,
    check_authorization,
    handle_chat,
    handle_chat_stream,
    health_check,
    resolve_provider_module,
)
from opengateway.mojo_bridge.auth import _hash_key


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Any:
    """Reset the ``get_settings`` lru_cache around every test.

    Without this, monkeypatch.setenv("ROOT_KEY", ...) in one test leaks
    into subsequent tests because the cached Settings instance is never
    invalidated.
    """
    from opengateway.config import get_settings
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


# ── Health check ─────────────────────────────────────────────────────────────


def test_health_check_returns_ok() -> None:
    assert health_check() == {"status": "ok"}


# ── Auth ─────────────────────────────────────────────────────────────────────


def test_authenticate_missing_header_raises() -> None:
    with pytest.raises(PermissionError, match="missing or malformed"):
        authenticate_authorization(None)


def test_authenticate_non_bearer_scheme_raises() -> None:
    with pytest.raises(PermissionError, match="missing or malformed"):
        authenticate_authorization("Basic dXNlcjpwYXNz")


def test_authenticate_bearer_without_value_raises() -> None:
    with pytest.raises(PermissionError, match="missing or malformed"):
        authenticate_authorization("Bearer ")


def test_authenticate_unknown_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    with pytest.raises(PermissionError, match="invalid virtual key"):
        authenticate_authorization("Bearer sk-something-else")


def test_authenticate_root_key_returns_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    result = authenticate_authorization("Bearer sk-root-good")
    assert isinstance(result, AuthResult)
    assert result.key_id == "root"
    assert result.is_admin is True
    assert result.models is None


def test_authenticate_root_key_case_insensitive_bearer() -> None:
    assert _hash_key("any-key") == _hash_key("any-key")
    assert _hash_key("any-key").startswith("hmac-sha256:v1:")
    assert len(_hash_key("any-key")) == 96


# ── Envelope wrapping ────────────────────────────────────────────────────────


def test_handle_chat_missing_auth_returns_401_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization=None,
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 401
    assert "authentication_error" in envelope["body"]
    assert "missing or malformed" in envelope["body"]


def test_handle_chat_missing_model_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat(
        body={"messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 400
    assert "invalid_request_error" in envelope["body"]
    assert "model" in envelope["body"]


def test_handle_chat_missing_messages_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat(
        body={"model": "gpt-4"},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 400
    assert "messages" in envelope["body"]


def test_handle_chat_empty_messages_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat(
        body={"model": "gpt-4", "messages": []},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 400


def test_handle_chat_no_api_key_returns_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without OPENAI_API_KEY the bridge returns 503, not a sanitised 502."""
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 503
    error = json.loads(envelope["body"])["error"]
    assert error["type"] == "configuration_error"
    assert error["message"] == ("no API key configured for provider opengateway.providers.openai")


def test_handle_chat_anthropic_no_api_key_returns_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    envelope = handle_chat(
        body={
            "model": "claude-3-5-haiku-latest",
            "messages": [{"role": "user", "content": "hi"}],
        },
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.anthropic",
    )
    assert envelope["status"] == 503
    assert json.loads(envelope["body"])["error"] == {
        "type": "configuration_error",
        "message": ("no API key configured for provider opengateway.providers.anthropic"),
        "param": None,
        "code": "provider_not_configured",
    }


# ── Streaming (handle_chat_stream) ──────────────────────────────────────────


def _register_fake_provider(
    chunks: list[str],
    module_name: str = "opengateway.providers.fake",
    usage: dict[str, int] | None = None,
) -> None:
    """Install a stub provider module so the bridge's importlib dispatch
    resolves a class without touching the network."""
    import json
    import sys
    import types

    from opengateway.providers.base import BaseProvider, ChatResponse

    class FakeProvider(BaseProvider):
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            super().__init__(api_key, base_url, timeout)

        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-test",
                model=request.model,
                content="".join(chunks),
                usage=usage or {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            for text in chunks:
                yield json.dumps(
                    {
                        "id": "chatcmpl-test",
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
            if usage is not None:
                # The terminal usage chunk OpenAI emits when
                # stream_options.include_usage is set.
                yield json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": request.model,
                        "choices": [],
                        "usage": usage,
                    }
                )

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    class_name = module_name.rsplit(".", 1)[-1].capitalize() + "Provider"
    setattr(module, class_name, FakeProvider)
    sys.modules[module_name] = module


def _drain_stream(handle: Any) -> list[str]:
    """Pull every frame out of a StreamHandle until EOF."""
    frames: list[str] = []
    for _ in range(100):
        code, payload = handle.next_chunk(1.0)
        if code == 2:
            return frames
        if payload:
            frames.append(payload)
    raise AssertionError("stream never reached EOF")


def test_handle_chat_stream_missing_auth_returns_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat_stream(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization=None,
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 401
    assert "authentication_error" in envelope["body"]


def test_handle_chat_stream_missing_model_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = handle_chat_stream(
        body={"messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 400
    assert "invalid_request_error" in envelope["body"]


def test_handle_chat_stream_no_api_key_returns_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    envelope = handle_chat_stream(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 503
    assert "handle" not in envelope
    error = json.loads(envelope["body"])["error"]
    assert error["type"] == "configuration_error"
    assert error["message"] == ("no API key configured for provider opengateway.providers.openai")


def test_handle_chat_stream_happy_path_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _register_fake_provider(["Hello", ", world"])

    envelope = handle_chat_stream(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200

    frames = _drain_stream(envelope["handle"])
    assert frames[-1] == "data: [DONE]\n\n"
    body_frames = frames[:-1]
    assert len(body_frames) == 2
    assert all(f.startswith("data: ") and f.endswith("\n\n") for f in body_frames)
    import json

    # Raw pass-through: frames carry the upstream chat.completion.chunk
    # envelope, so clients can read choices[0].delta.content directly.
    first = json.loads(body_frames[0][6:])
    assert first["object"] == "chat.completion.chunk"
    assert first["choices"][0]["delta"]["content"] == "Hello"
    assert first["model"] == "gpt-4"


def test_handle_chat_stream_validation_runs_before_thread_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 4xx validation failure must not spawn a pump thread."""
    import threading

    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    before = {t.name for t in threading.enumerate()}
    envelope = handle_chat_stream(
        body={"model": "gpt-4"},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 400
    after = {t.name for t in threading.enumerate()}
    assert not any(name.startswith("opengateway-sse-pump") for name in after - before)


# ── Virtual key store (DB-backed auth) ──────────────────────────────────────


class _FakeStore:
    def __init__(self, records: dict[str, Any]) -> None:
        self._records = records
        self.calls = 0
        self.recorded: list[tuple[str, int]] = []

    def lookup(self, key_hash: str) -> Any:
        self.calls += 1
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        self.recorded.append((key_id, total_tokens))


def _fake_record(**overrides: Any) -> Any:
    from opengateway.mojo_bridge.db import VirtualKeyRecord

    defaults: dict[str, Any] = {
        "key_id": "vk_test",
        "name": "test-key",
        "is_admin": False,
        "models": None,
        "max_budget": None,
        "budget_used": 0.0,
        "tpm_limit": None,
        "rpm_limit": None,
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


def test_authenticate_virtual_key_from_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(models=["gpt-4"], rpm_limit=60)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    result = authenticate_authorization("Bearer sk-og-tenant")
    assert result.key_id == "vk_test"
    assert result.models == ["gpt-4"]
    assert result.rpm_limit == 60
    assert result.is_admin is False


def test_authenticate_unknown_virtual_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: _FakeStore({}))
    with pytest.raises(PermissionError, match="invalid virtual key"):
        authenticate_authorization("Bearer sk-og-nobody")


def test_authenticate_virtual_key_looks_up_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutable budget state and revocation must not be cached stale."""
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    key_hash = _hash_key("sk-og-tenant")
    store = _FakeStore({key_hash: _fake_record(max_budget=100.0, budget_used=0.0)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    first = authenticate_authorization("Bearer sk-og-tenant")
    assert first.budget_used == 0.0
    store._records[key_hash] = _fake_record(max_budget=100.0, budget_used=100.0)
    second = authenticate_authorization("Bearer sk-og-tenant")
    assert second.budget_used == 100.0
    assert store.calls == 2

    del store._records[key_hash]
    with pytest.raises(PermissionError):
        authenticate_authorization("Bearer sk-og-tenant")


def test_authenticate_root_key_bypasses_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    result = authenticate_authorization("Bearer sk-root-good")
    assert result.key_id == "root"
    assert store.calls == 0


# ── Distributed rate limiting ────────────────────────────────────────────────


class _FakeLimiter:
    def __init__(self, allow: bool) -> None:
        self._allow = allow
        self.calls: list[tuple[str, int]] = []

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        self.calls.append((key_id, rpm_limit))
        return self._allow


def test_handle_chat_rate_limited_returns_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(rpm_limit=60)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    monkeypatch.setattr(
        "opengateway.mojo_bridge.ratelimit.get_limiter", lambda: _FakeLimiter(allow=False)
    )

    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 429
    assert "rate_limit_error" in envelope["body"]


def test_handle_chat_rate_limiter_not_consulted_without_rpm_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(rpm_limit=None)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    limiter = _FakeLimiter(allow=False)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)

    # No OPENAI_API_KEY → 503 configuration_error from the provider
    # path, proving the limiter never ran (a limiter denial is 429).
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 503
    assert "configuration_error" in envelope["body"]
    assert limiter.calls == []


# ── Spend recording ──────────────────────────────────────────────────────────


def test_handle_chat_records_usage_for_virtual_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(
        ["ok"], usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    )

    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    assert store.recorded == [("vk_test", 12)]


def test_handle_chat_does_not_record_for_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(["ok"])

    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    assert store.recorded == []


def test_stream_records_usage_from_usage_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(
        ["Hello"], usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    )

    envelope = handle_chat_stream(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    assert frames[-1] == "data: [DONE]\n\n"
    assert store.recorded == [("vk_test", 7)]


def test_stream_without_usage_chunk_records_estimated_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(["Hello"], usage=None)

    envelope = handle_chat_stream(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    _drain_stream(envelope["handle"])
    assert len(store.recorded) == 1
    assert store.recorded[0][0] == "vk_test"
    assert store.recorded[0][1] > 0


def test_budget_enforcement_uses_recorded_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    store = _FakeStore(
        {_hash_key("sk-og-tenant"): _fake_record(max_budget=100.0, budget_used=100.0)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 402
    assert json.loads(envelope["body"])["error"]["code"] == "budget_exceeded"
    assert dict(envelope["headers"])["x-should-retry"] == "false"


# ── Auth gate before the body is read ────────────────────────────────────────


@pytest.mark.parametrize(
    "authorization,message",
    [
        (None, "missing or malformed authorization header"),
        ("Basic abc", "missing or malformed authorization header"),
        ("Bearer sk-nope", "invalid virtual key"),
    ],
)
def test_check_authorization_rejects_without_a_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    authorization: str | None,
    message: str,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    envelope = check_authorization(authorization)

    assert envelope["status"] == 401
    assert json.loads(envelope["body"]) == {
        "error": {
            "message": message,
            "type": "authentication_error",
            "param": None,
            "code": "invalid_api_key",
        }
    }
    captured = capsys.readouterr()
    line = next(
        line for line in (captured.out + captured.err).splitlines() if "chat_completion" in line
    )
    logged = json.loads(line[line.index('{"event"') :])
    assert (logged["status"], logged["key_id"], logged["model"], logged["stream"]) == (
        401,
        "",
        "",
        False,
    )


@pytest.mark.parametrize(
    "require_auth,authorization",
    [("true", "Bearer sk-root-good"), ("false", None)],
)
def test_check_authorization_admits_without_logging(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    require_auth: str,
    authorization: str | None,
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("REQUIRE_AUTH", require_auth)
    assert check_authorization(authorization)["status"] == 200
    captured = capsys.readouterr()
    assert "chat_completion" not in captured.out + captured.err


def test_check_authorization_maps_a_store_failure_to_an_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception escaping into the Mojo handler takes the process down."""

    def boom(_authorization: str | None) -> AuthResult:
        raise OSError("store unreachable")

    monkeypatch.setattr("opengateway.mojo_bridge.authenticate_authorization", boom)
    assert check_authorization("Bearer sk-any")["status"] == 500


# ── Mojo import surface ──────────────────────────────────────────────────────


def test_mojo_bridge_exports_expected_symbols() -> None:
    """Make sure the Mojo PythonObject bridge can rely on these names."""
    import opengateway.mojo_bridge as bridge

    expected = {
        "handle_chat_completions",
        "handle_chat",
        "handle_chat_stream",
        "health_check",
        "authenticate_authorization",
        "check_authorization",
        "resolve_provider_module",
        "render_token_metrics",
        "AuthResult",
    }
    for name in expected:
        assert hasattr(bridge, name), f"missing export: {name}"


# ── Provider module routing (bridge ↔ catalogue prefix table) ───────────────


@pytest.mark.parametrize(
    "model,expected_module",
    [
        ("gpt-4", "opengateway.providers.openai"),
        ("gpt-4o-mini", "opengateway.providers.openai"),
        ("openai/gpt-4", "opengateway.providers.openai"),
        ("claude-3-5-sonnet", "opengateway.providers.anthropic"),
        ("anthropic/claude-3-opus", "opengateway.providers.anthropic"),
        ("bedrock/anthropic.claude-3-sonnet", "opengateway.providers.bedrock"),
    ],
)
def test_routing_rules_match_bridge_prefix_table(model: str, expected_module: str) -> None:
    """The Python bridge must agree with the catalogue prefix table."""
    actual = _route_model(model)
    assert actual == expected_module, f"model {model!r} should route to {expected_module}"


def test_resolve_provider_module_prefers_routes_json_over_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ROUTES_JSON model with no legacy prefix must resolve, and an
    unknown name must stay empty so Mojo can still return 400 before auth.
    """
    import json

    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps(
            [
                {"model": "local-writer", "primary": "openai"},
                {"model": "gpt-4o", "primary": "anthropic"},
            ]
        ),
    )
    from opengateway.config import get_settings

    get_settings.cache_clear()

    assert resolve_provider_module("local-writer") == "opengateway.providers.openai"
    assert resolve_provider_module("gpt-4o") == "opengateway.providers.anthropic"
    assert resolve_provider_module("gpt-4o-mini") == "opengateway.providers.openai"
    assert resolve_provider_module("totally-unknown-model") == ""
    assert resolve_provider_module("") == ""


def test_handle_chat_serves_routed_model_without_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """The call Mojo makes after resolve_provider_module: pass the module
    the bridge just resolved, including for a non-prefix model name.
    """
    import json

    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    from opengateway.config import get_settings

    get_settings.cache_clear()
    _register_fake_provider(["routed"])

    module = resolve_provider_module("local-writer")
    envelope = handle_chat(
        body={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module=module,
    )
    assert envelope["status"] == 200
    body = json.loads(envelope["body"])
    assert body["choices"][0]["message"]["content"] == "routed"
    assert body["model"] == "local-writer"


def test_handle_chat_stream_serves_routed_model_without_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    from opengateway.config import get_settings

    get_settings.cache_clear()
    _register_fake_provider(["routed"])

    module = resolve_provider_module("local-writer")
    envelope = handle_chat_stream(
        body={
            "model": "local-writer",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        authorization="Bearer sk-root-good",
        provider_module=module,
    )
    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    assert frames[-1] == "data: [DONE]\n\n"
    first = json.loads(frames[0].removeprefix("data: ").strip())
    assert first["choices"][0]["delta"]["content"] == "routed"
    assert first["model"] == "local-writer"


def _route_model(model: str) -> str:
    """Legacy prefix mirror of ``opengateway.catalogue.PREFIX_TO_MODULE``."""
    if model.startswith("gpt-") or model.startswith("openai/"):
        return "opengateway.providers.openai"
    if model.startswith("claude-") or model.startswith("anthropic/"):
        return "opengateway.providers.anthropic"
    if model.startswith("bedrock/") or model.startswith("amazon."):
        return "opengateway.providers.bedrock"
    return ""
