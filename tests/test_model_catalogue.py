"""Tests for model IDs, discovery, provider ordering and availability (#132, #133)."""

from __future__ import annotations

import json
import sys
import types
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.catalogue import (
    ProviderOffer,
    build_catalogue,
    clear_runtime_overrides,
    default_provider_order,
    reset_provider_order,
    set_provider_order,
)
from opengateway.catalogue import test_custom_model as run_custom_model_test
from opengateway.config import get_settings
from opengateway.errors import ProviderNotServedError
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat, handle_chat_completions, handle_chat_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.models import handle_models_request

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
CHAT = {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Any:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    clear_runtime_overrides()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    yield
    clear_runtime_overrides()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


def _register_provider(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    *,
    content: str = "ok",
    error: BaseException | None = None,
    calls: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    from opengateway.providers.base import BaseProvider, ChatResponse

    recorded = calls if calls is not None else []

    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            recorded.append((module_name, request.model))
            if error is not None:
                raise error
            return ChatResponse(
                id="chatcmpl-fake",
                model=request.model,
                content=content,
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            recorded.append((module_name, request.model))
            if error is not None:
                raise error
            yield json.dumps(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": request.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": content},
                            "finish_reason": None,
                        }
                    ],
                }
            )
            yield json.dumps(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": request.model,
                    "choices": [],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            )

        async def close(self) -> None:
            await self._client.aclose()

    module = types.ModuleType(module_name)
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)
    return recorded


def _set_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    models: list[dict[str, Any]] | None = None,
    providers: list[dict[str, Any]] | None = None,
    routes: list[dict[str, Any]] | None = None,
) -> None:
    if models is not None:
        monkeypatch.setenv("MODELS_JSON", json.dumps(models))
    if providers is not None:
        monkeypatch.setenv("PROVIDERS_JSON", json.dumps(providers))
    if routes is not None:
        monkeypatch.setenv("ROUTES_JSON", json.dumps(routes))
    get_settings.cache_clear()


class _FakeStore:
    def __init__(self, records: dict[str, Any]) -> None:
        self._records = records

    def lookup(self, key_hash: str) -> Any:
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        pass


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


def _use_store(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    key = "sk-og-tenant"
    store = _FakeStore({_hash_key(key): _record(**overrides)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)


def _drain(handle: Any) -> list[str]:
    frames: list[str] = []
    for _ in range(20):
        code, payload = handle.next_chunk(1.0)
        if code == 2:
            return frames
        if payload:
            frames.append(payload)
    raise AssertionError("stream did not finish")


# ── Provider ordering ───────────────────────────────────────────────────────


def test_default_provider_order_price_first_party_id_and_retiring_last() -> None:
    today = date(2026, 12, 31)
    offers = (
        ProviderOffer(
            provider="retiring",
            module="m",
            upstream_model="retiring",
            input_price_per_1k=0.0,
            output_price_per_1k=0.0,
            first_party=True,
            retiring_at=today + timedelta(days=3),
        ),
        ProviderOffer(
            provider="far_retiring",
            module="m",
            upstream_model="far_retiring",
            input_price_per_1k=0.0,
            output_price_per_1k=0.0,
            first_party=True,
            retiring_at=today + timedelta(days=15),
        ),
        ProviderOffer(
            provider="zeta",
            module="m",
            upstream_model="zeta",
            input_price_per_1k=0.5,
            output_price_per_1k=0.5,
            first_party=False,
        ),
        ProviderOffer(
            provider="alpha",
            module="m",
            upstream_model="alpha",
            input_price_per_1k=0.5,
            output_price_per_1k=0.5,
            first_party=False,
        ),
        ProviderOffer(
            provider="bravo",
            module="m",
            upstream_model="bravo",
            input_price_per_1k=1.0,
            output_price_per_1k=1.0,
            first_party=True,
        ),
        ProviderOffer(
            provider="missing",
            module="m",
            upstream_model="missing",
            first_party=True,
        ),
        ProviderOffer(
            provider="exact_14",
            module="m",
            upstream_model="exact_14",
            input_price_per_1k=0.1,
            output_price_per_1k=0.1,
            retiring_at=today + timedelta(days=14),
        ),
    )
    ordered = [offer.provider for offer in default_provider_order(offers, today=today)]
    assert ordered == [
        "far_retiring",
        "alpha",
        "zeta",
        "bravo",
        "missing",
        "retiring",
        "exact_14",
    ]
    assert set(ordered[-2:]) == {"retiring", "exact_14"}


def test_price_uses_catalogue_and_missing_prices_are_deterministic() -> None:
    monkeypatch_today = date(2026, 12, 31)
    offers = (
        ProviderOffer(provider="b", module="m", upstream_model="x", first_party=True),
        ProviderOffer(provider="a", module="m", upstream_model="x", first_party=True),
        ProviderOffer(
            provider="c",
            module="m",
            upstream_model="x",
            input_price_per_1k=5.0,
            output_price_per_1k=5.0,
        ),
    )
    first = default_provider_order(offers, today=monkeypatch_today)
    second = default_provider_order(tuple(reversed(offers)), today=monkeypatch_today)
    assert [o.provider for o in first] == ["c", "a", "b"]
    assert [o.provider for o in second] == ["c", "a", "b"]


# ── Canonical IDs and legacy compatibility ──────────────────────────────────


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_canonical_provider_model_id_routes_and_echoes_caller_id(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="hi")
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            }
        ],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "aliases": ["gpt-4o-mini"],
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "openai",
                                "model": "gpt-4o-mini",
                                "input_price_per_1k": 0.00015,
                                "output_price_per_1k": 0.0006,
                            }
                        ]
                    }
                },
            }
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=CHAT, headers=ROOT)
        assert response.status_code == 200
        payload = response.json()
    else:
        envelope = handle_chat(
            CHAT,
            f"Bearer {ROOT_KEY}",
            "",
        )
        assert envelope["status"] == 200
        payload = json.loads(envelope["body"])

    assert calls == [("opengateway.providers.fakeopenai", "gpt-4o-mini")]
    assert payload["model"] == "openai/gpt-4o-mini"
    assert payload["choices"][0]["message"]["content"] == "hi"


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_legacy_canonical_ids_and_prefixes_still_route(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="legacy")
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            }
        ],
        routes=[
            {
                "model": "gpt-4o-mini",
                "primary": "openai",
                "input_price_per_1k": 0.00015,
                "output_price_per_1k": 0.0006,
            }
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=body, headers=ROOT)
        assert response.status_code == 200
        payload = response.json()
    else:
        envelope = handle_chat(body, f"Bearer {ROOT_KEY}", "opengateway.providers.openai")
        assert envelope["status"] == 200
        payload = json.loads(envelope["body"])

    assert payload["model"] == "gpt-4o-mini"
    assert calls == [("opengateway.providers.fakeopenai", "gpt-4o-mini")]


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_canonical_stream_echoes_caller_model(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="chunk")
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            }
        ],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "aliases": ["gpt-4o-mini"],
                "routes": {
                    "openai": {"providers": [{"provider": "openai", "model": "gpt-4o-mini"}]}
                },
            }
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    body = {**CHAT, "stream": True}

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=body, headers=ROOT)
        assert response.status_code == 200
        first = json.loads(response.text.split("\n\n", 1)[0].removeprefix("data: "))
    else:
        envelope = handle_chat_stream(body, f"Bearer {ROOT_KEY}", "")
        assert envelope["status"] == 200
        frame = _drain(envelope["handle"])[0]
        first = json.loads(frame.removeprefix("data: ").strip())
    assert first["model"] == "openai/gpt-4o-mini"
    assert first["choices"][0]["delta"]["content"] == "chunk"


# ── Provider order overrides and headers ────────────────────────────────────


def _two_provider_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider_order: list[str] | None = None,
    route_extra: dict[str, Any] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    openai_calls = _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="o")
    anthropic_calls = _register_provider(
        monkeypatch, "opengateway.providers.fakeanthropic", content="a"
    )
    route: dict[str, Any] = {
        "providers": [
            {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "input_price_per_1k": 1.0,
                "output_price_per_1k": 1.0,
                "first_party": False,
            },
            {
                "provider": "anthropic",
                "model": "claude-3-5-haiku",
                "input_price_per_1k": 0.5,
                "output_price_per_1k": 0.5,
                "first_party": False,
            },
        ]
    }
    if provider_order is not None:
        route["provider_order"] = provider_order
    if route_extra:
        route.update(route_extra)
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            },
            {
                "id": "anthropic",
                "module": "opengateway.providers.fakeanthropic",
                "requires_key": True,
                "api_key_env": "ANTHROPIC_API_KEY",
            },
        ],
        models=[
            {
                "id": "shared/model",
                "aliases": ["shared"],
                "routes": {"openai": route},
            }
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    return openai_calls, anthropic_calls


def test_provider_order_defaults_to_cheapest_and_can_be_overridden_and_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _two_provider_env(monkeypatch)
    catalogue = build_catalogue()
    entry = catalogue.find("shared/model")
    assert entry is not None
    route = entry.routes["openai"]
    assert route.provider_order_override is None

    with TestClient(app) as client:
        response = client.get("/v1/models/shared/model", headers=ROOT)
    assert response.status_code == 200
    assert response.json()["provider_order"] == ["anthropic", "openai"]

    set_provider_order("shared/model", "openai", ["openai", "anthropic"])
    with TestClient(app) as client:
        override = client.get("/v1/models/shared/model", headers=ROOT)
    assert override.json()["provider_order"] == ["openai", "anthropic"]
    assert override.json()["provider_order_override"] == ["openai", "anthropic"]

    reset_provider_order("shared/model", "openai")
    with TestClient(app) as client:
        reset = client.get("/v1/models/shared/model", headers=ROOT)
    assert reset.json()["provider_order"] == ["anthropic", "openai"]
    assert reset.json()["provider_order_override"] is None


def test_config_provider_order_override_and_null_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_provider_env(monkeypatch, provider_order=["openai", "anthropic"])
    with TestClient(app) as client:
        overridden = client.get("/v1/models/shared/model", headers=ROOT)
    assert overridden.json()["provider_order"] == ["openai", "anthropic"]

    monkeypatch.delenv("MODELS_JSON")
    _two_provider_env(monkeypatch, provider_order=None)
    with TestClient(app) as client:
        default = client.get("/v1/models/shared/model", headers=ROOT)
    assert default.json()["provider_order"] == ["anthropic", "openai"]


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_x_og_provider_allow_list_selects_provider(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    openai_calls, anthropic_calls = _two_provider_env(monkeypatch)
    body = {"model": "shared/model", "messages": [{"role": "user", "content": "hi"}]}
    headers = {**ROOT, "x-og-provider": "openai"}

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "o"
    else:
        envelope = handle_chat_completions(
            json.dumps(body),
            f"Bearer {ROOT_KEY}",
            provider_header="openai",
            provider_order_header="",
        )
        assert envelope["status"] == 200
        assert json.loads(envelope["body"])["choices"][0]["message"]["content"] == "o"
    assert openai_calls and not anthropic_calls


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_x_og_provider_order_preference(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    openai_calls, anthropic_calls = _two_provider_env(monkeypatch)
    body = {"model": "shared/model", "messages": [{"role": "user", "content": "hi"}]}
    headers = {**ROOT, "x-og-provider-order": "openai,anthropic"}

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "o"
    else:
        envelope = handle_chat_completions(
            json.dumps(body),
            f"Bearer {ROOT_KEY}",
            provider_header="",
            provider_order_header="openai,anthropic",
        )
        assert envelope["status"] == 200
        assert json.loads(envelope["body"])["choices"][0]["message"]["content"] == "o"
    assert openai_calls and not anthropic_calls


@pytest.mark.parametrize(
    "header_value",
    ["bogus", "OpenAI", "openai,,anthropic", "openai,", "openai,openai", "openai, ,anthropic"],
)
def test_malformed_or_unknown_provider_header_returns_400(
    header_value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_provider_env(monkeypatch)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "shared/model", "messages": [{"role": "user", "content": "hi"}]},
            headers={**ROOT, "x-og-provider": header_value},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_unknown_provider_order_header_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_provider_env(monkeypatch)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "shared/model", "messages": [{"role": "user", "content": "hi"}]},
            headers={**ROOT, "x-og-provider-order": "nope"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_allowed_provider_not_serving_model_returns_422_with_available_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _two_provider_env(monkeypatch)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "shared/model", "messages": [{"role": "user", "content": "hi"}]},
            headers={**ROOT, "x-og-provider": "bedrock"},
        )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "provider_not_served"
    assert "openai" in error["message"] and "anthropic" in error["message"]
    assert response.headers["x-og-available-providers"] == "anthropic,openai"


def test_provider_not_served_error_class_carries_available_header() -> None:
    error = ProviderNotServedError("no", available_providers=["a", "b"])
    assert error.status == 422
    assert error.extra_headers == {"x-og-available-providers": "a,b"}


def test_ordered_providers_failover_across_more_than_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _register_provider(
        monkeypatch,
        "opengateway.providers.fakealpha",
        error=httpx.ConnectError("down"),
        calls=[],
    )
    beta_calls = _register_provider(monkeypatch, "opengateway.providers.fakebeta", content="beta")
    _register_provider(monkeypatch, "opengateway.providers.fakegamma", content="gamma")
    _set_env(
        monkeypatch,
        providers=[
            {"id": "alpha", "module": "opengateway.providers.fakealpha"},
            {"id": "beta", "module": "opengateway.providers.fakebeta"},
            {"id": "gamma", "module": "opengateway.providers.fakegamma"},
        ],
        models=[
            {
                "id": "alpha/shared",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "alpha",
                                "input_price_per_1k": 0.1,
                                "output_price_per_1k": 0.1,
                            },
                            {
                                "provider": "beta",
                                "input_price_per_1k": 0.2,
                                "output_price_per_1k": 0.2,
                            },
                            {
                                "provider": "gamma",
                                "input_price_per_1k": 0.3,
                                "output_price_per_1k": 0.3,
                            },
                        ]
                    }
                },
            }
        ],
    )
    body = {"model": "alpha/shared", "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "beta"
    assert calls and beta_calls


# ── Discovery and availability ──────────────────────────────────────────────


def _discovery_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="o")
    _register_provider(monkeypatch, "opengateway.providers.fakeanthropic", content="a")
    monkeypatch.setattr(
        "opengateway.mojo_bridge.chat._load_provider_class",
        lambda _module: (_ for _ in ()).throw(AssertionError("provider called")),
    )
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            },
            {
                "id": "anthropic",
                "module": "opengateway.providers.fakeanthropic",
                "requires_key": True,
                "api_key_env": "ANTHROPIC_API_KEY",
            },
        ],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "aliases": ["gpt-4o-mini"],
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "openai",
                                "model": "gpt-4o-mini",
                                "input_price_per_1k": 0.00015,
                                "output_price_per_1k": 0.0006,
                            },
                            {
                                "provider": "anthropic",
                                "model": "claude-3-5-haiku",
                                "input_price_per_1k": 0.0008,
                                "output_price_per_1k": 0.004,
                            },
                        ],
                        "context_window": 128000,
                        "max_output_tokens": 16384,
                        "pricing": {"input_per_1k": 0.00015, "output_per_1k": 0.0006},
                    }
                },
            },
            {
                "id": "openai/hidden",
                "listed": False,
                "routes": {"openai": {"providers": [{"provider": "openai", "model": "gpt-4o"}]}},
            },
            {
                "id": "openai/disabled",
                "enabled": False,
                "routes": {"openai": {"providers": [{"provider": "openai", "model": "gpt-4o"}]}},
            },
            {
                "id": "anthropic/claude",
                "routes": {
                    "openai": {
                        "providers": [{"provider": "anthropic", "model": "claude-3-5-sonnet"}]
                    }
                },
            },
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    return calls


def test_list_models_reflects_key_access_and_never_calls_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    _use_store(monkeypatch, models=["gpt-4o-mini"])  # legacy alias grants canonical model
    headers = {"Authorization": "Bearer sk-og-tenant"}
    with TestClient(app) as client:
        response = client.get("/v1/models", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "list"
    ids = [row["id"] for row in payload["data"]]
    assert ids == ["openai/gpt-4o-mini"]
    row = payload["data"][0]
    assert row["dialect"] == "openai"
    assert row["availability"] == "available"
    assert row["trust"] == "reviewed"
    assert row["provider_order"] == ["openai", "anthropic"]
    assert row["pricing"] == {
        "input_per_1k": 0.00015,
        "output_per_1k": 0.0006,
        "currency": "USD",
    }
    assert [p["id"] for p in row["providers"]] == ["openai", "anthropic"]
    assert row["providers"][0]["eligible"] is True
    assert row["context_window"] == 128000


def test_list_models_requires_auth_and_supports_gemini_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    with TestClient(app) as client:
        missing = client.get("/v1/models")
        gemini = client.get("/v1/models", headers={"x-goog-api-key": ROOT_KEY})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_api_key"
    assert gemini.status_code == 200
    payload = gemini.json()
    assert "models" in payload
    by_name = {model["name"]: model for model in payload["models"]}
    assert "models/openai/gpt-4o-mini" in by_name
    assert by_name["models/openai/gpt-4o-mini"]["providerOrder"] == ["openai", "anthropic"]
    assert by_name["models/openai/gpt-4o-mini"]["supportedGenerationMethods"] == ["generateContent"]


def test_single_model_lookup_returns_route_metadata_and_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    with TestClient(app) as client:
        canonical = client.get("/v1/models/openai/gpt-4o-mini", headers=ROOT)
        alias = client.get("/v1/models/gpt-4o-mini", headers=ROOT)
        missing = client.get("/v1/models/nope/model", headers=ROOT)
    assert canonical.status_code == 200
    assert canonical.json()["providers"][0]["module"] == "opengateway.providers.fakeopenai"
    assert alias.status_code == 200
    assert alias.json()["id"] == "openai/gpt-4o-mini"
    assert alias.json()["requested_id"] == "gpt-4o-mini"
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "model_not_found"


def test_hidden_model_not_listed_but_still_serves_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    calls = _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="hidden")
    monkeypatch.setattr(
        "opengateway.mojo_bridge.chat._load_provider_class",
        lambda module: sys.modules[module].FakeProvider,
    )
    with TestClient(app) as client:
        listed = client.get("/v1/models", headers=ROOT).json()["data"]
        lookup = client.get("/v1/models/openai/hidden", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/hidden", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert "openai/hidden" not in [row["id"] for row in listed]
    assert lookup.json()["availability"] == "not_listed"
    assert lookup.json()["listed"] is False
    assert chat.status_code == 200
    assert chat.json()["choices"][0]["message"]["content"] == "hidden"
    assert calls


def test_disabled_model_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _discovery_env(monkeypatch)
    with TestClient(app) as client:
        lookup = client.get("/v1/models/openai/disabled", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/disabled", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert lookup.json()["availability"] == "provider_off"
    assert lookup.json()["enabled"] is False
    assert chat.status_code == 404
    assert chat.json()["error"]["code"] == "model_not_found"


def test_restricted_state_omitted_from_list_and_chat_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    _use_store(monkeypatch, models=["anthropic/claude"])
    headers = {"Authorization": "Bearer sk-og-tenant"}
    with TestClient(app) as client:
        listed = client.get("/v1/models", headers=headers)
        lookup = client.get("/v1/models/openai/gpt-4o-mini", headers=headers)
        include = client.get("/v1/models?include_unavailable=true", headers=headers)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=headers,
        )
    assert [row["id"] for row in listed.json()["data"]] == ["anthropic/claude"]
    assert lookup.json()["availability"] == "restricted"
    states = {row["id"]: row["availability"] for row in include.json()["data"]}
    assert states["openai/gpt-4o-mini"] == "restricted"
    assert chat.status_code == 403
    assert chat.json()["error"]["code"] == "permission_denied"


def test_needs_provider_key_and_provider_off_states(monkeypatch: pytest.MonkeyPatch) -> None:
    _discovery_env(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY")
    with TestClient(app) as client:
        missing_key = client.get("/v1/models/openai/gpt-4o-mini", headers=ROOT)
        listed = client.get("/v1/models", headers=ROOT)
    assert missing_key.json()["availability"] == "available"  # anthropic still configured
    assert missing_key.json()["providers"][0]["availability"] == "needs_provider_key"
    assert listed.status_code == 200

    # Disable both providers for the model: state is provider_off.
    _set_env(
        monkeypatch,
        providers=[
            {"id": "openai", "enabled": False},
            {"id": "anthropic", "enabled": False},
        ],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "routes": {
                    "openai": {
                        "providers": [
                            {"provider": "openai", "model": "gpt-4o-mini"},
                            {"provider": "anthropic", "model": "claude-3-5-haiku"},
                        ]
                    }
                },
            }
        ],
    )
    with TestClient(app) as client:
        off = client.get("/v1/models/openai/gpt-4o-mini", headers=ROOT)
        off_list = client.get("/v1/models", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert off.json()["availability"] == "provider_off"
    assert off_list.json()["data"] == []
    assert chat.status_code == 503
    assert chat.json()["error"]["code"] == "provider_unavailable"


def test_needs_provider_key_state_when_no_provider_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _discovery_env(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "routes": {
                    "openai": {"providers": [{"provider": "openai", "model": "gpt-4o-mini"}]}
                },
            }
        ],
    )
    with TestClient(app) as client:
        lookup = client.get("/v1/models/openai/gpt-4o-mini", headers=ROOT)
        listed = client.get("/v1/models", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert lookup.json()["availability"] == "needs_provider_key"
    assert listed.json()["data"] == []
    assert chat.status_code == 503
    assert chat.json()["error"]["code"] == "provider_not_configured"


def test_workspace_paused_state_and_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    _discovery_env(monkeypatch)
    monkeypatch.setenv("WORKSPACE_PAUSED", "true")
    get_settings.cache_clear()
    with TestClient(app) as client:
        lookup = client.get("/v1/models/openai/gpt-4o-mini", headers=ROOT)
        listed = client.get("/v1/models", headers=ROOT)
        include = client.get("/v1/models?include_unavailable=true", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert lookup.json()["availability"] == "workspace_paused"
    assert listed.json()["data"] == []
    assert any(row["availability"] == "workspace_paused" for row in include.json()["data"])
    assert chat.status_code == 403
    assert chat.json()["error"]["code"] == "permission_denied"


def test_mojo_models_request_matches_fastapi(monkeypatch: pytest.MonkeyPatch) -> None:
    _discovery_env(monkeypatch)
    envelope = handle_models_request("/v1/models", f"Bearer {ROOT_KEY}")
    assert envelope["status"] == 200
    payload = json.loads(envelope["body"])
    assert [row["id"] for row in payload["data"]] == [
        "anthropic/claude",
        "openai/gpt-4o-mini",
    ]
    single = handle_models_request("/v1/models/openai/gpt-4o-mini", f"Bearer {ROOT_KEY}")
    assert single["status"] == 200
    assert json.loads(single["body"])["id"] == "openai/gpt-4o-mini"
    gemini = handle_models_request("/v1/models", None, x_goog_api_key=ROOT_KEY)
    assert "models" in json.loads(gemini["body"])


# ── Bootstrapping, custom models and aliases ────────────────────────────────


def test_routes_json_bootstraps_catalogue_pricing_and_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    _set_env(
        monkeypatch,
        routes=[
            {
                "model": "gpt-4o",
                "primary": "openai",
                "fallback": "anthropic",
                "input_price_per_1k": 0.0025,
                "output_price_per_1k": 0.01,
                "max_output_tokens": 4096,
            }
        ],
    )
    with TestClient(app) as client:
        response = client.get("/v1/models", headers=ROOT)
    data = response.json()["data"]
    assert len(data) == 1
    row = data[0]
    assert row["id"] == "openai/gpt-4o"
    assert row["aliases"] == ["gpt-4o"]
    assert row["provider_order"] == ["openai", "anthropic"]
    assert row["pricing"]["input_per_1k"] == 0.0025
    assert row["max_output_tokens"] == 4096


def test_custom_model_alias_and_unreviewed_trust_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _register_provider(monkeypatch, "opengateway.providers.fakecustom", content="custom")
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "custom",
                "module": "opengateway.providers.fakecustom",
                "requires_key": False,
            }
        ],
        models=[
            {
                "id": "base/model",
                "routes": {
                    "openai": {"providers": [{"provider": "custom", "model": "base-upstream"}]}
                },
            },
            {
                "id": "custom/my-model",
                "custom": True,
                "enabled": False,
                "aliases": ["my-alias"],
                "routes": {
                    "openai": {"providers": [{"provider": "custom", "model": "upstream-custom"}]}
                },
            },
            {
                "id": "acme/alias-of-mini",
                "alias_of": "base/model",
                "aliases": ["acme-mini"],
            },
        ],
    )

    tested = run_custom_model_test("custom/my-model")
    assert tested["ok"] is True
    assert tested["trust"] == "unreviewed"
    assert tested["enabled"] is False

    with TestClient(app) as client:
        disabled_chat = client.post(
            "/v1/chat/completions",
            json={"model": "my-alias", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert disabled_chat.status_code == 404

    # Enable the custom model and verify trust marker in discovery and chat.
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "custom",
                "module": "opengateway.providers.fakecustom",
                "requires_key": False,
            }
        ],
        models=[
            {
                "id": "base/model",
                "routes": {
                    "openai": {"providers": [{"provider": "custom", "model": "base-upstream"}]}
                },
            },
            {
                "id": "custom/my-model",
                "custom": True,
                "enabled": True,
                "aliases": ["my-alias"],
                "routes": {
                    "openai": {"providers": [{"provider": "custom", "model": "upstream-custom"}]}
                },
            },
            {
                "id": "acme/alias-of-mini",
                "alias_of": "base/model",
                "aliases": ["acme-mini"],
            },
        ],
    )
    with TestClient(app) as client:
        lookup = client.get("/v1/models/custom/my-model", headers=ROOT)
        chat = client.post(
            "/v1/chat/completions",
            json={"model": "my-alias", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
        alias_lookup = client.get("/v1/models/acme/alias-of-mini", headers=ROOT)
        alias_chat = client.post(
            "/v1/chat/completions",
            json={"model": "acme-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert lookup.json()["trust"] == "unreviewed"
    assert chat.status_code == 200
    assert chat.headers["x-og-model-trust"] == "unreviewed"
    assert calls == [
        ("opengateway.providers.fakecustom", "upstream-custom"),
        ("opengateway.providers.fakecustom", "base-upstream"),
    ]
    assert alias_lookup.json()["trust"] == "unreviewed"
    assert alias_lookup.json()["provider_order"] == ["custom"]
    assert alias_chat.status_code == 200
    assert alias_chat.headers["x-og-model-trust"] == "unreviewed"


def test_mojo_custom_model_returns_trust_header(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_provider(monkeypatch, "opengateway.providers.fakecustom", content="custom")
    _set_env(
        monkeypatch,
        providers=[{"id": "custom", "module": "opengateway.providers.fakecustom"}],
        models=[
            {
                "id": "custom/my-model",
                "custom": True,
                "routes": {
                    "openai": {"providers": [{"provider": "custom", "model": "upstream-custom"}]}
                },
            }
        ],
    )
    envelope = handle_chat(
        {"model": "custom/my-model", "messages": [{"role": "user", "content": "hi"}]},
        f"Bearer {ROOT_KEY}",
        "",
    )
    assert envelope["status"] == 200
    assert dict(envelope["headers"])["x-og-model-trust"] == "unreviewed"


def test_duplicate_aliases_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "a/one",
                "aliases": ["dup"],
                "routes": {"openai": {"providers": [{"provider": "openai"}]}},
            },
            {
                "id": "a/two",
                "aliases": ["dup"],
                "routes": {"openai": {"providers": [{"provider": "openai"}]}},
            },
        ],
    )
    with pytest.raises(ValueError, match="duplicate model alias"):
        build_catalogue()


def test_custom_model_with_missing_adapter_reports_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_env(
        monkeypatch,
        providers=[{"id": "ghost", "module": "opengateway.providers.ghost"}],
        models=[
            {
                "id": "ghost/model",
                "custom": True,
                "routes": {"openai": {"providers": [{"provider": "ghost", "model": "m"}]}},
            }
        ],
    )
    result = run_custom_model_test("ghost/model")
    assert result["ok"] is False
    assert "provider adapter not installed" in result["providers"][0]["error"]


def test_per_dialect_routes_are_represented_but_only_supported_dialects_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_env(
        monkeypatch,
        providers=[{"id": "openai", "requires_key": False}],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "routes": {
                    "openai": {"providers": [{"provider": "openai", "model": "gpt-4o-mini"}]},
                    "anthropic": {"providers": [{"provider": "openai", "model": "gpt-4o-mini"}]},
                },
            }
        ],
    )
    catalogue = build_catalogue()
    entry = catalogue.find("openai/gpt-4o-mini")
    assert entry is not None
    assert set(entry.routes) == {"openai", "anthropic"}
    with TestClient(app) as client:
        rows = client.get("/v1/models", headers=ROOT).json()["data"]
    assert [row["dialect"] for row in rows] == ["anthropic", "openai"]


def test_key_allow_list_accepts_canonical_or_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_provider(monkeypatch, "opengateway.providers.fakeopenai", content="ok")
    _set_env(
        monkeypatch,
        providers=[
            {
                "id": "openai",
                "module": "opengateway.providers.fakeopenai",
                "requires_key": True,
                "api_key_env": "OPENAI_API_KEY",
            }
        ],
        models=[
            {
                "id": "openai/gpt-4o-mini",
                "aliases": ["gpt-4o-mini"],
                "routes": {
                    "openai": {"providers": [{"provider": "openai", "model": "gpt-4o-mini"}]}
                },
            }
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _use_store(monkeypatch, models=["openai/gpt-4o-mini"])
    headers = {"Authorization": "Bearer sk-og-tenant"}
    with TestClient(app) as client:
        legacy_request = client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers=headers,
        )
        canonical_request = client.post(
            "/v1/chat/completions",
            json=CHAT,
            headers=headers,
        )
    assert legacy_request.status_code == 200
    assert canonical_request.status_code == 200
