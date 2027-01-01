"""Per-key TPM enforcement (issue #99).

``tpm_limit`` is reserved before the provider call. The reservation is
the same upper bound as the cost cap. A denial does not add tokens.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from opengateway.config import RouteRule, get_settings
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.ratelimit import RedisRateLimiter, projected_sliding_window
from opengateway.mojo_bridge.routing import estimate_request_tokens
from tests.test_fastapi_virtual_keys import (
    BODY,
    ROOT,
    TENANT,
    TENANT_KEY,
    _install_counting_provider,
    _post,
    _record,
    _use_root,
)
from tests.test_fastapi_virtual_keys import (
    _FakeStore as _FastApiStore,
)

ROOT_KEY = "sk-root-good"
TENANT_BEARER = "Bearer sk-og-tenant"
CHAT_BODY = {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]}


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

    def lookup(self, key_hash: str) -> Any:
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        return None


def _fake_record(**overrides: Any) -> Any:
    from opengateway.mojo_bridge.db import VirtualKeyRecord

    defaults: dict[str, Any] = {
        "key_id": "vk_test",
        "name": "test-key",
        "is_admin": False,
        "models": None,
        "max_budget": None,
        "budget_used": 0.0,
        "max_cost_usd": None,
        "tpm_limit": None,
        "rpm_limit": None,
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


class _FakeLimiter:
    def __init__(self, *, allow: bool = True, allow_tokens: bool = True) -> None:
        self._allow = allow
        self._allow_tokens = allow_tokens
        self.calls: list[tuple[str, int]] = []
        self.token_calls: list[tuple[str, int, int]] = []

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        self.calls.append((key_id, rpm_limit))
        return self._allow

    def allow_tokens(self, key_id: str, tpm_limit: int, tokens: int) -> bool:
        self.token_calls.append((key_id, tpm_limit, tokens))
        return self._allow_tokens


def _install_limiter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    allow: bool = True,
    allow_tokens: bool = True,
) -> _FakeLimiter:
    limiter = _FakeLimiter(allow=allow, allow_tokens=allow_tokens)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)
    return limiter


def _route_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()


def _expected_tokens(body: dict[str, Any] | None = None) -> int:
    rule = RouteRule(model="local-writer", primary="opengateway.providers.fake")
    return estimate_request_tokens(rule, body or CHAT_BODY)


# ── Estimate ─────────────────────────────────────────────────────────────────


def test_projected_window_decays_the_previous_minute() -> None:
    assert projected_sliding_window(100, 10, 0.25, 5) == 90.0


def test_estimate_prefers_max_tokens_over_the_route_ceiling() -> None:
    rule = RouteRule(model="m", primary="openai", max_output_tokens=100)
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 7}
    prompt = max(1, len(json.dumps(body["messages"])) // 4)
    assert estimate_request_tokens(rule, body) == prompt + 7


def test_estimate_uses_route_ceiling_then_default() -> None:
    messages = [{"role": "user", "content": "hi"}]
    prompt = max(1, len(json.dumps(messages)) // 4)
    routed = RouteRule(model="m", primary="openai", max_output_tokens=100)
    assert estimate_request_tokens(routed, {"messages": messages}) == prompt + 100
    assert estimate_request_tokens(None, {"messages": messages}) == prompt + 4096


# ── Redis window ─────────────────────────────────────────────────────────────


class _MemoryRedis:
    def __init__(self) -> None:
        self.data: dict[str, int] = {}
        self.expires: dict[str, int] = {}

    async def get(self, key: str) -> int | None:
        return self.data.get(key)

    async def incr(self, key: str) -> int:
        self.data[key] = self.data.get(key, 0) + 1
        return self.data[key]

    async def incrby(self, key: str, amount: int) -> int:
        self.data[key] = self.data.get(key, 0) + int(amount)
        return self.data[key]

    async def eval(
        self,
        _script: str,
        _numkeys: int,
        current_key: str,
        previous_key: str,
        limit: int,
        amount: int,
        elapsed: float,
        ttl: int,
    ) -> int:
        """Stand-in for the limiter's atomic admit-and-increment Lua script."""
        previous = self.data.get(previous_key, 0)
        estimated = previous * (1.0 - float(elapsed)) + self.data.get(current_key, 0)
        if estimated + int(amount) > int(limit):
            return 0
        if await self.incrby(current_key, int(amount)) == int(amount):
            await self.expire(current_key, int(ttl))
        return 1

    async def expire(self, key: str, seconds: int) -> bool:
        self.expires[key] = seconds
        return True

    async def aclose(self) -> None:
        return None


def _redis_limiter(
    monkeypatch: pytest.MonkeyPatch, now: float = 120.0
) -> tuple[RedisRateLimiter, _MemoryRedis]:
    memory = _MemoryRedis()
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.time.time", lambda: now)
    monkeypatch.setattr("redis.asyncio.from_url", lambda _url: memory)
    return RedisRateLimiter("redis://localhost/0"), memory


def test_redis_rpm_window_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter, memory = _redis_limiter(monkeypatch, now=150.0)
    memory.data["opengateway:ratelimit:vk:1"] = 8

    # Halfway through the minute, four previous requests still count.
    assert limiter.allow("vk", 5) is True
    assert memory.expires["opengateway:ratelimit:vk:2"] == 120
    assert limiter.allow("vk", 5) is False


def test_redis_rpm_error_fails_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limiter, memory = _redis_limiter(monkeypatch)

    async def unavailable(*_args: object) -> int:
        raise ConnectionError("redis down")

    monkeypatch.setattr(memory, "eval", unavailable)
    assert limiter.allow("vk", 1) is True
    assert "redis rate-limit check failed; admitting request" in capsys.readouterr().err


def test_token_admission_reserves_and_denial_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter, memory = _redis_limiter(monkeypatch)
    memory.data["opengateway:tpm:vk:1"] = 80

    assert limiter.allow_tokens("vk", 100, 30) is False
    assert "opengateway:tpm:vk:2" not in memory.data

    assert limiter.allow_tokens("vk", 100, 20) is True
    assert memory.data["opengateway:tpm:vk:2"] == 20
    assert memory.expires["opengateway:tpm:vk:2"] == 120

    assert limiter.allow_tokens("vk", 100, 20) is False
    assert memory.data["opengateway:tpm:vk:2"] == 20


def test_token_window_decays_previous_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Halfway through the minute the previous bucket counts half."""
    limiter, memory = _redis_limiter(monkeypatch, now=150.0)
    memory.data["opengateway:tpm:vk:1"] = 80
    memory.data["opengateway:tpm:vk:2"] = 20

    assert limiter.allow_tokens("vk", 100, 30) is True
    assert memory.data["opengateway:tpm:vk:2"] == 50


def test_token_buckets_are_separate_from_rpm(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter, memory = _redis_limiter(monkeypatch)
    assert limiter.allow("vk", 10) is True
    assert limiter.allow_tokens("vk", 100, 5) is True
    assert memory.data["opengateway:ratelimit:vk:2"] == 1
    assert memory.data["opengateway:tpm:vk:2"] == 5


def test_redis_token_error_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(_url: str) -> Any:
        raise ConnectionError("redis down")

    monkeypatch.setattr("redis.asyncio.from_url", _down)
    assert RedisRateLimiter("redis://localhost/0").allow_tokens("vk", 10, 5) is True


# ── Bridge ───────────────────────────────────────────────────────────────────


def test_handle_chat_tpm_denial_is_429_before_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _route_fake(monkeypatch)
    from tests.test_mojo_bridge import _register_fake_provider

    _register_fake_provider(["ok"])
    limiter = _install_limiter(monkeypatch, allow_tokens=False)
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(tpm_limit=50)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat(
        body=CHAT_BODY,
        authorization=TENANT_BEARER,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 429
    assert "rate_limit_error" in envelope["body"]
    assert "50 tpm" in envelope["body"]
    assert limiter.token_calls == [("vk_test", 50, _expected_tokens())]


def test_handle_chat_stream_tpm_denial_is_json_429(monkeypatch: pytest.MonkeyPatch) -> None:
    _route_fake(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow_tokens=False)
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(tpm_limit=50)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat_stream(
        body={**CHAT_BODY, "stream": True},
        authorization=TENANT_BEARER,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 429
    assert "handle" not in envelope
    assert "50 tpm" in envelope["body"]
    assert limiter.token_calls[0][0] == "vk_test"


def test_handle_chat_reserves_tokens_when_under_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _route_fake(monkeypatch)
    from tests.test_mojo_bridge import _register_fake_provider

    _register_fake_provider(["ok"])
    limiter = _install_limiter(monkeypatch, allow_tokens=True)
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(tpm_limit=50_000)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat(
        body=CHAT_BODY,
        authorization=TENANT_BEARER,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    assert limiter.token_calls == [("vk_test", 50_000, _expected_tokens())]


def test_tpm_is_not_consulted_without_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    limiter = _install_limiter(monkeypatch, allow_tokens=False)
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(tpm_limit=None)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat(
        body={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        authorization=TENANT_BEARER,
        provider_module="opengateway.providers.openai",
    )

    assert envelope["status"] == 503
    assert limiter.token_calls == []


def test_rpm_denial_runs_before_tpm(monkeypatch: pytest.MonkeyPatch) -> None:
    _route_fake(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow=False, allow_tokens=False)
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record(rpm_limit=2, tpm_limit=50)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    envelope = handle_chat(
        body=CHAT_BODY,
        authorization=TENANT_BEARER,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 429
    assert "2 rpm" in envelope["body"]
    assert limiter.calls == [("vk_test", 2)]
    assert limiter.token_calls == []


# ── FastAPI ──────────────────────────────────────────────────────────────────


def _fastapi_store(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    store = _FastApiStore(
        {_hash_key(TENANT_KEY): _record(models=None, rpm_limit=None, **overrides)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)


def test_fastapi_tpm_denial_is_429_before_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    _route_fake(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow_tokens=False)
    _fastapi_store(monkeypatch, tpm_limit=50)

    response = _post(BODY, TENANT)

    assert response.status_code == 429
    body = response.json()["error"]
    assert body["type"] == "rate_limit_error"
    assert "50 tpm" in body["message"]
    assert limiter.token_calls == [("vk_test", 50, _expected_tokens())]
    assert calls == {"chat": 0, "chat_stream": 0}


def test_fastapi_stream_tpm_denial_is_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    _route_fake(monkeypatch)
    calls = _install_counting_provider()
    _install_limiter(monkeypatch, allow_tokens=False)
    _fastapi_store(monkeypatch, tpm_limit=50)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 429
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert calls == {"chat": 0, "chat_stream": 0}


def test_fastapi_tpm_allows_under_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    _route_fake(monkeypatch)
    calls = _install_counting_provider()
    limiter = _install_limiter(monkeypatch, allow_tokens=True)
    _fastapi_store(monkeypatch, tpm_limit=50_000)

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert limiter.token_calls == [("vk_test", 50_000, _expected_tokens())]
    assert calls["chat"] == 1


def test_fastapi_tpm_beats_missing_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow_tokens=False)
    _fastapi_store(monkeypatch, tpm_limit=50)

    response = _post(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        TENANT,
    )

    assert response.status_code == 429
    assert "50 tpm" in response.json()["error"]["message"]
    assert limiter.token_calls


def test_fastapi_root_key_skips_tpm(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    limiter = _install_limiter(monkeypatch, allow_tokens=False)

    response = _post(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        ROOT,
    )

    assert response.status_code == 503
    assert limiter.token_calls == []
