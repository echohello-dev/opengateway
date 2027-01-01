"""FastAPI virtual key lookup through the shared store (issue #65).

The dev server used to accept only the root key. A bearer token that
the Mojo bridge resolves via ``VirtualKeyStore`` must now authenticate
on ``POST /v1/chat/completions``, and the route's existing allow-list
and token-budget checks must apply to that key.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from opengateway.auth import AuthService
from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge.auth import _hash_key

ROOT_KEY = "sk-root-test-secure-key-1234"
TENANT_KEY = "sk-og-tenant"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
TENANT = {"Authorization": f"Bearer {TENANT_KEY}"}
BODY = {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Any:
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


def _record(**overrides: Any) -> Any:
    from opengateway.mojo_bridge.db import VirtualKeyRecord

    defaults: dict[str, Any] = {
        "key_id": "vk_test",
        "name": "test-key",
        "is_admin": False,
        "models": ["local-writer"],
        "max_budget": None,
        "budget_used": 0.0,
        "tpm_limit": None,
        "rpm_limit": 60,
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


def _use_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()


def _request(authorization: str) -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"authorization", authorization.encode())],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
    )


def _post(json_body: dict[str, Any], headers: dict[str, str]) -> Any:
    with TestClient(app) as client:
        return client.post("/v1/chat/completions", json=json_body, headers=headers)


def test_authenticate_copies_store_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore(
        {_hash_key(TENANT_KEY): _record(max_budget=5.0, budget_used=1.0, max_cost_usd=1.25)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    virtual_key = asyncio.run(
        AuthService(root_key=ROOT_KEY).authenticate(_request(f"Bearer {TENANT_KEY}"))
    )

    assert virtual_key.key_id == "vk_test"
    assert virtual_key.name == "test-key"
    assert virtual_key.is_admin is False
    assert virtual_key.models == ["local-writer"]
    assert virtual_key.max_budget == 5.0
    assert virtual_key.budget_used == 1.0
    assert virtual_key.max_cost_usd == 1.25
    assert virtual_key.rpm_limit == 60
    assert virtual_key.key_hash == _hash_key(TENANT_KEY)
    assert store.calls == 1


def test_stored_virtual_key_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _use_root(monkeypatch)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=None)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(["from-store"])

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from-store"
    assert store.calls == 1


def test_stored_key_rejects_model_outside_allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=["other-model"])})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "model not allowed for this key: local-writer"
    assert store.calls == 1


def test_stored_key_rejects_exhausted_token_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore(
        {_hash_key(TENANT_KEY): _record(models=None, max_budget=100.0, budget_used=100.0)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_exceeded"
    assert response.json()["error"]["message"] == "budget exceeded"
    assert store.calls == 1


def test_unknown_virtual_key_stays_401(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "invalid virtual key"
    # Lookup tries the current peppered hash and the legacy SHA-256 fallback.
    assert store.calls == 2


def test_missing_store_stays_root_key_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: None)

    denied = _post(BODY, TENANT)
    assert denied.status_code == 401

    root = _post(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        ROOT,
    )
    assert root.status_code == 503
    assert "no API key configured" in root.json()["error"]["message"]


def test_root_key_does_not_call_store(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        ROOT,
    )

    assert response.status_code == 503
    assert store.calls == 0


_PRICED_LOCAL = {
    "model": "local-writer",
    "primary": "opengateway.providers.fake",
    "input_price_per_1k": 0.00015,
    "output_price_per_1k": 0.0006,
    "max_output_tokens": 16384,
}


def _set_priced_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUTES_JSON", json.dumps([_PRICED_LOCAL]))
    get_settings.cache_clear()


def _install_counting_provider() -> dict[str, int]:
    """Stub the local-writer provider and count chat / chat_stream calls."""
    import sys

    from tests.test_mojo_bridge import _register_fake_provider

    _register_fake_provider(["ok"])
    provider_cls = sys.modules["opengateway.providers.fake"].FakeProvider
    calls = {"chat": 0, "chat_stream": 0}
    original_chat = provider_cls.chat
    original_stream = provider_cls.chat_stream

    async def chat(self: Any, request: Any) -> Any:
        calls["chat"] += 1
        return await original_chat(self, request)

    async def chat_stream(self: Any, request: Any) -> Any:
        calls["chat_stream"] += 1
        async for chunk in original_stream(self, request):
            yield chunk

    provider_cls.chat = chat  # type: ignore[method-assign]
    provider_cls.chat_stream = chat_stream  # type: ignore[method-assign]
    return calls


def _over_cap_body(*, stream: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "local-writer",
        "messages": [{"role": "user", "content": "hi"}],
        # 20000 output tokens × $0.0006 / 1k = $0.012, over a $0.01 cap.
        "max_tokens": 20000,
    }
    if stream:
        body["stream"] = True
    return body


def test_fastapi_cost_cap_rejects_before_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """An over-cap estimate is 402 budget_exceeded and the provider is not called."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, max_cost_usd=0.01)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(_over_cap_body(), TENANT)

    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_exceeded"
    detail = response.json()["error"]["message"]
    assert "cost budget exceeded" in detail
    assert "max_cost_usd" in detail
    assert calls == {"chat": 0, "chat_stream": 0}


def test_fastapi_cost_cap_allows_request_under_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, max_cost_usd=10.0)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(
        {
            "model": "local-writer",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
        },
        TENANT,
    )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "ok"
    assert calls["chat"] == 1
    assert calls["chat_stream"] == 0


def test_fastapi_cost_cap_skipped_when_key_has_no_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_cost_usd unset means the estimate is not a reason to reject."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, max_cost_usd=None)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(_over_cap_body(), TENANT)

    assert response.status_code == 200
    assert calls["chat"] == 1


def test_fastapi_cost_cap_skipped_without_a_priced_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prefix routing has no price, so a tiny cap must not become a 402."""
    _use_root(monkeypatch)
    monkeypatch.delenv("ROUTES_JSON", raising=False)
    get_settings.cache_clear()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, max_cost_usd=0.0001)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 20000,
        },
        TENANT,
    )

    assert response.status_code == 503
    assert "no API key configured" in response.json()["error"]["message"]


def test_fastapi_stream_cost_cap_rejects_before_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    """stream: true still returns JSON 402, not an empty event stream."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, max_cost_usd=0.01)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(_over_cap_body(stream=True), TENANT)

    assert response.status_code == 402
    assert response.headers["x-should-retry"] == "false"
    assert "cost budget exceeded" in response.json()["error"]["message"]
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert calls == {"chat": 0, "chat_stream": 0}


def test_root_key_has_no_dollar_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The root key is uncapped even when the route carries prices."""
    _use_root(monkeypatch)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps(
            [
                {
                    "model": "gpt-4o-mini",
                    "primary": "openai",
                    "input_price_per_1k": 0.00015,
                    "output_price_per_1k": 0.0006,
                    "max_output_tokens": 16384,
                }
            ]
        ),
    )
    get_settings.cache_clear()

    response = _post(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 20000,
        },
        ROOT,
    )

    assert response.status_code == 503
    assert "no API key configured" in response.json()["error"]["message"]


class _FakeLimiter:
    def __init__(self, allow: bool) -> None:
        self._allow = allow
        self.calls: list[tuple[str, int]] = []

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        self.calls.append((key_id, rpm_limit))
        return self._allow


def _install_limiter(monkeypatch: pytest.MonkeyPatch, *, allow: bool) -> _FakeLimiter:
    limiter = _FakeLimiter(allow)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)
    return limiter


def test_fastapi_rpm_limit_rejects_before_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """A denied RPM check is 429 and the provider is not called."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow=False)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=2)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"
    assert response.headers["x-should-retry"] == "true"
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert 1 <= int(response.headers["retry-after-ms"]) <= 60_000
    detail = response.json()["error"]["message"]
    assert "rate limit exceeded" in detail
    assert "2 rpm" in detail
    assert limiter.calls == [("vk_test", 2)]
    assert calls == {"chat": 0, "chat_stream": 0}


def test_fastapi_stream_rpm_limit_rejects_before_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    """stream: true still returns JSON 429, not an event stream."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow=False)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=2)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 429
    assert "rate limit exceeded" in response.json()["error"]["message"]
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert limiter.calls == [("vk_test", 2)]
    assert calls == {"chat": 0, "chat_stream": 0}


def test_fastapi_rpm_limit_not_consulted_without_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """No rpm_limit means the limiter is not asked, and the request proceeds."""
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow=False)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=None)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "ok"
    assert limiter.calls == []
    assert calls["chat"] == 1


def test_fastapi_rpm_limit_allows_request_under_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    _set_priced_local(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow=True)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=60)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert limiter.calls == [("vk_test", 60)]
    assert calls["chat"] == 1


def test_fastapi_rpm_limit_beats_missing_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A limited key is 429 rather than 503 when the upstream key is unset."""
    _use_root(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow=False)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=2)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
        },
        TENANT,
    )

    assert response.status_code == 429
    assert "rate limit exceeded" in response.json()["error"]["message"]
    assert limiter.calls == [("vk_test", 2)]


def test_root_key_skips_rpm_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The root key has no rpm_limit, so a denying limiter is not consulted."""
    _use_root(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow=False)

    response = _post(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
        },
        ROOT,
    )

    assert response.status_code == 503
    assert "no API key configured" in response.json()["error"]["message"]
    assert limiter.calls == []


# ── Spend recording (issue #71) ──────────────────────────────────────────────


_USAGE_12 = {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}


def _route_fake_local(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()


def _store_for(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> _FakeStore:
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=None, rpm_limit=None, **overrides)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    return store


def test_fastapi_records_usage_for_virtual_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch)
    _register_fake_provider(["ok"], usage=_USAGE_12)

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert store.recorded == [("vk_test", 12)]


def test_fastapi_does_not_record_for_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _route_fake_local(monkeypatch)
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_fake_provider(["ok"], usage=_USAGE_12)

    response = _post(BODY, ROOT)

    assert response.status_code == 200
    assert store.recorded == []


def test_fastapi_does_not_record_when_budget_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch, max_budget=100.0, budget_used=100.0)

    response = _post(BODY, TENANT)

    assert response.status_code == 402
    assert store.recorded == []


def test_fastapi_stream_records_usage_from_usage_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch)
    _register_fake_provider(
        ["Hello"], usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    )

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert store.recorded == [("vk_test", 7)]


def test_fastapi_stream_without_usage_chunk_records_estimated_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch)
    _register_fake_provider(["Hello"], usage=None)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert "data: [DONE]" in response.text
    assert len(store.recorded) == 1
    assert store.recorded[0][0] == "vk_test"
    assert store.recorded[0][1] > 0


def test_fastapi_stream_records_usage_seen_before_mid_stream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    import httpx

    from opengateway.providers.base import BaseProvider

    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch)

    class FakeProvider(BaseProvider):
        async def chat_stream(self, request: Any) -> Any:
            yield json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": request.model,
                    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 4},
                }
            )
            raise httpx.ReadTimeout("stopped")

        async def close(self) -> None:
            return None

    module = types.ModuleType("opengateway.providers.fake")
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    sys.modules["opengateway.providers.fake"] = module

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert store.recorded == [("vk_test", 4)]


def test_fastapi_stream_failure_before_first_frame_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    import httpx

    from opengateway.providers.base import BaseProvider

    _route_fake_local(monkeypatch)
    store = _store_for(monkeypatch)

    class FakeProvider(BaseProvider):
        async def chat_stream(self, request: Any) -> Any:
            raise httpx.ReadTimeout("down")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            return None

    module = types.ModuleType("opengateway.providers.fake")
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    sys.modules["opengateway.providers.fake"] = module

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 502
    assert store.recorded == []


async def test_fastapi_stream_client_disconnect_still_records_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the relay before it finishes still settles observed usage."""
    import threading

    from opengateway.main import _relay_chat_stream

    recorded: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "opengateway.main.record_usage_for",
        lambda key_id, total: recorded.append((key_id, total)),
    )

    async def upstream() -> Any:
        yield json.dumps(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 7, "total_tokens": 9},
            }
        )
        await asyncio.Event().wait()

    stream = upstream()
    first = await stream.__anext__()
    relay = _relay_chat_stream(
        stream,
        first,
        key_id="vk_test",
        model="local-writer",
        cancel=threading.Event(),
        on_mid_stream_error=lambda exc: None,
        started=0.0,
        route=None,
    )
    frame = await relay.__anext__()
    assert frame.startswith("data:")
    await relay.aclose()

    assert recorded == [("vk_test", 9)]
