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

ROOT_KEY = "sk-root-change-me"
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

    def lookup(self, key_hash: str) -> Any:
        self.calls += 1
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        return None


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
    store = _FakeStore({_hash_key(TENANT_KEY): _record(max_budget=5.0, budget_used=1.0)})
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
    assert response.json()["detail"] == "Model not allowed for this key"
    assert store.calls == 1


def test_stored_key_rejects_exhausted_token_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore(
        {_hash_key(TENANT_KEY): _record(models=None, max_budget=100.0, budget_used=100.0)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 429
    assert response.json()["detail"] == "Budget exceeded"
    assert store.calls == 1


def test_unknown_virtual_key_stays_401(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore({})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    response = _post(BODY, TENANT)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid virtual key"
    assert store.calls == 1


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
    assert "no API key configured" in root.json()["detail"]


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
