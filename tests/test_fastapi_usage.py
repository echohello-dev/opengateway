"""FastAPI records token spend the same way the Mojo bridge does (issue #72).

``budget_used`` only moves when a completion actually finishes. The root
key has no row, a client that disconnects mid-stream is not billed, and
a failure before the first byte records nothing.
"""

from __future__ import annotations

import json
import sys
import threading
import types
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app, iterate_completion_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.providers.base import BaseProvider
from tests.test_mojo_bridge import _register_fake_provider

ROOT_KEY = "sk-root-change-me"
TENANT_KEY = "sk-og-tenant"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
TENANT = {"Authorization": f"Bearer {TENANT_KEY}"}
BODY = {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]}
ROUTES = [{"model": "local-writer", "primary": "opengateway.providers.fake"}]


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
        self.recorded: list[tuple[str, int]] = []

    def lookup(self, key_hash: str) -> Any:
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        self.recorded.append((key_id, total_tokens))


def _record(**overrides: Any) -> Any:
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


def _arm(monkeypatch: pytest.MonkeyPatch, store: _FakeStore) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("ROUTES_JSON", json.dumps(ROUTES))
    get_settings.cache_clear()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)


def _install(provider: type[BaseProvider]) -> None:
    module = types.ModuleType("opengateway.providers.fake")
    module.FakeProvider = provider  # type: ignore[attr-defined]
    sys.modules["opengateway.providers.fake"] = module


def _post(json_body: dict[str, Any], headers: dict[str, str]) -> Any:
    with TestClient(app) as client:
        return client.post("/v1/chat/completions", json=json_body, headers=headers)


def test_fastapi_unary_records_usage_for_virtual_key(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)
    _register_fake_provider(
        ["ok"], usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    )

    response = _post(BODY, TENANT)

    assert response.status_code == 200
    assert response.json()["usage"]["total_tokens"] == 12
    assert store.recorded == [("vk_test", 12)]


def test_fastapi_unary_does_not_record_for_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore({})
    _arm(monkeypatch, store)
    _register_fake_provider(["ok"])

    response = _post(BODY, ROOT)

    assert response.status_code == 200
    assert store.recorded == []


def test_fastapi_unary_failure_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> Any:
            raise RuntimeError("upstream down")

    _install(_Boom)

    response = _post(BODY, TENANT)

    assert response.status_code == 502
    assert store.recorded == []


def test_fastapi_stream_records_usage_from_usage_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)
    _register_fake_provider(
        ["Hello"], usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    )

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert '"total_tokens": 7' in response.text
    assert store.recorded == [("vk_test", 7)]


def test_fastapi_stream_without_usage_chunk_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)
    _register_fake_provider(["Hello"], usage=None)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert store.recorded == []


def test_fastapi_stream_records_after_mid_stream_error(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)

    class _DiesMidStream(BaseProvider):
        async def chat_stream(self, request: Any):
            yield json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 8, "total_tokens": 9},
                }
            )
            raise RuntimeError("upstream died")

    _install(_DiesMidStream)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert store.recorded == [("vk_test", 9)]


async def test_fastapi_stream_disconnect_does_not_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the stream after the first frame must not bill the key.

    The first frame already carries ``usage``. ``aclose`` is the same
    signal Starlette sends when the client goes away, and the Mojo pump
    skips recording on cancel.
    """
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)

    async def _rest() -> AsyncGenerator[str, None]:
        yield "second"

    usage_chunk = json.dumps(
        {"usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}
    )
    cancel = threading.Event()
    frames = iterate_completion_stream(
        _rest(),
        usage_chunk,
        cancel,
        key_id="vk_test",
        model="local-writer",
        primary_module="opengateway.providers.fake",
        fallback_module=None,
    )
    first = await frames.__anext__()
    assert '"total_tokens": 7' in first
    await frames.aclose()

    assert cancel.is_set()
    assert store.recorded == []


def test_fastapi_stream_failure_before_first_frame_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    _arm(monkeypatch, store)

    class _Boom(BaseProvider):
        async def chat_stream(self, request: Any):
            raise RuntimeError("nope")
            yield ""  # pragma: no cover

    _install(_Boom)

    response = _post({**BODY, "stream": True}, TENANT)

    assert response.status_code == 502
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert store.recorded == []
