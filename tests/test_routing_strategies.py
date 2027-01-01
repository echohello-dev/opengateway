"""Declarative routing strategies, routers, failover classes and attempts (#134)."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.errors import InvalidRequestError, InvalidStrategyError, ModelNotFoundError
from opengateway.failover import (
    classify_failure,
    context_window_allows,
    is_continuation_request,
    is_self_contained_text_request,
    parse_max_attempts_header,
    validate_max_attempts,
)
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat
from opengateway.mojo_bridge.routing import chat_with_fallback
from opengateway.routers import (
    clear_routing_state,
    create_router,
    create_strategy,
    delete_router,
    delete_strategy,
    explain_router,
    get_router,
    get_strategy,
    list_routers,
    list_strategies,
    set_builtin_router_state,
    update_router,
    update_strategy,
)
from opengateway.strategies import (
    evaluate_member,
    validate_strategy,
)

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
CHAT = {"model": "router/pick", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    clear_routing_state()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    yield
    clear_routing_state()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


def _set_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    models: list[dict[str, Any]] | None = None,
    providers: list[dict[str, Any]] | None = None,
    benchmarks: list[dict[str, Any]] | None = None,
    routers: list[dict[str, Any]] | None = None,
    strategies: list[dict[str, Any]] | None = None,
    routes: list[dict[str, Any]] | None = None,
) -> None:
    if models is not None:
        monkeypatch.setenv("MODELS_JSON", json.dumps(models))
    if providers is not None:
        monkeypatch.setenv("PROVIDERS_JSON", json.dumps(providers))
    if benchmarks is not None:
        monkeypatch.setenv("BENCHMARKS_JSON", json.dumps(benchmarks))
    if routers is not None:
        monkeypatch.setenv("ROUTERS_JSON", json.dumps(routers))
    if strategies is not None:
        monkeypatch.setenv("STRATEGIES_JSON", json.dumps(strategies))
    if routes is not None:
        monkeypatch.setenv("ROUTES_JSON", json.dumps(routes))
    get_settings.cache_clear()


def _install_provider(
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
    *,
    content: str = "ok",
    outcomes: list[BaseException | None] | None = None,
    calls: list[tuple[str, str]] | None = None,
    stream_chunks: list[str] | None = None,
) -> list[tuple[str, str]]:
    from opengateway.providers.base import BaseProvider, ChatResponse

    module_name = f"opengateway.providers.fake_{provider_id}"
    recorded = calls if calls is not None else []
    state = {"index": 0}

    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            recorded.append((provider_id, request.model))
            index = state["index"]
            state["index"] += 1
            outcome = outcomes[index] if outcomes is not None and index < len(outcomes) else None
            if outcome is not None:
                raise outcome
            return ChatResponse(
                id=f"chatcmpl-{provider_id}",
                model=request.model,
                content=content,
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            recorded.append((provider_id, request.model))
            index = state["index"]
            state["index"] += 1
            outcome = outcomes[index] if outcomes is not None and index < len(outcomes) else None
            if outcome is not None:
                raise outcome
            for text in stream_chunks if stream_chunks is not None else [content]:
                yield json.dumps(
                    {
                        "id": f"chatcmpl-{provider_id}",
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

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)
    return recorded


def _models_env(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    providers = kwargs.pop(
        "providers",
        [
            {"id": "alpha", "module": "opengateway.providers.fake_alpha", "requires_key": False},
            {"id": "beta", "module": "opengateway.providers.fake_beta", "requires_key": False},
            {"id": "gamma", "module": "opengateway.providers.fake_gamma", "requires_key": False},
        ],
    )
    models = kwargs.pop(
        "models",
        [
            {
                "id": "alpha/fast",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "alpha",
                                "model": "fast",
                                "input_price_per_1k": 0.1,
                                "output_price_per_1k": 0.2,
                            }
                        ],
                        "context_window": 8000,
                    }
                },
            },
            {
                "id": "beta/smart",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "beta",
                                "model": "smart",
                                "input_price_per_1k": 1.0,
                                "output_price_per_1k": 2.0,
                            }
                        ],
                        "context_window": 128000,
                    }
                },
            },
            {
                "id": "gamma/tiny",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "gamma",
                                "model": "tiny",
                                "input_price_per_1k": 0.01,
                                "output_price_per_1k": 0.02,
                            }
                        ],
                        "context_window": 100,
                    }
                },
            },
        ],
    )
    benchmarks = kwargs.pop(
        "benchmarks",
        [
            {
                "model": "alpha/fast",
                "provider": "alpha",
                "dialect": "openai",
                "intelligence": 70,
                "time_per_task": 100,
                "metric_versions": {
                    "intelligence": "bench-v1",
                    "time-per-task": "latency-v1",
                },
                "source": "test",
            },
            {
                "model": "beta/smart",
                "provider": "beta",
                "dialect": "openai",
                "intelligence": 90,
                "time_per_task": 800,
                "metric_versions": {
                    "intelligence": "bench-v1",
                    "time-per-task": "latency-v1",
                },
                "source": "test",
            },
            {
                "model": "gamma/tiny",
                "provider": "gamma",
                "dialect": "openai",
                "intelligence": 50,
                "time_per_task": 20,
                "metric_versions": {
                    "intelligence": "bench-v1",
                    "time-per-task": "latency-v1",
                },
                "source": "test",
            },
        ],
    )
    _set_env(monkeypatch, models=models, providers=providers, benchmarks=benchmarks, **kwargs)


def _drain(handle: Any) -> list[str]:
    frames: list[str] = []
    for _ in range(50):
        code, payload = handle.next_chunk(1.0)
        if code == 2:
            return frames
        if payload:
            frames.append(payload)
    raise AssertionError("stream did not finish")


# ── Strategy validation / DSL ───────────────────────────────────────────────


def test_builtin_strategies_validate_and_have_digests() -> None:
    for name in ("ordered", "cheapest", "highest_quality"):
        definition = validate_strategy({"id": name, "type": name}, strategy_id=name)
        assert definition.id == name
        assert definition.schema_version == "strategy-tree.v1"
        assert len(definition.digest) == 64


def test_strategy_tree_v1_supports_filters_and_and_sort() -> None:
    spec = {
        "id": "smart-cheap",
        "type": "custom",
        "schema": "strategy-tree.v1",
        "metric_versions": {
            "intelligence": "bench-v1",
            "time-per-task": "latency-v1",
        },
        "price": {"input_weight": 0.7, "output_weight": 0.3},
        "token_assumption": {"input_tokens": 500, "output_tokens": 250},
        "pipeline": [
            {
                "filter": {
                    "and": [
                        {"fact": "intelligence", "op": ">=", "value": 60},
                        {"fact": "cost-per-task", "op": "<", "value": 0.01},
                    ]
                }
            },
            {"filter": {"fact": "time-per-task", "op": "<=", "value": 500}},
            {"filter": {"fact": "price", "op": ">", "value": 0}},
            {
                "sort": [
                    {"fact": "intelligence", "order": "desc"},
                    {"fact": "cost-per-task", "order": "asc"},
                    {"fact": "time-per-task", "order": "asc"},
                    {"fact": "price", "order": "asc"},
                ]
            },
        ],
    }
    definition = validate_strategy(spec)
    assert definition.kind == "custom"
    assert definition.digest == validate_strategy(spec).digest
    changed = {**spec, "price": {"input_weight": 0.1, "output_weight": 0.9}}
    assert validate_strategy(changed).digest != definition.digest
    decision = evaluate_member(
        definition,
        {"intelligence": 80, "cost-per-task": 0.005, "time-per-task": 100, "price": 1.0},
    )
    assert decision.eligible
    rejected = evaluate_member(
        definition,
        {"intelligence": 80, "cost-per-task": 0.02, "time-per-task": 100, "price": 1.0},
    )
    assert not rejected.eligible
    assert rejected.reason is not None
    assert rejected.reason["code"] == "filter_failed"
    assert rejected.reason["value"] == 0.02


@pytest.mark.parametrize(
    "spec",
    [
        {"type": "ordered", "schema": "strategy-tree.v9"},
        {"type": "unknown"},
        {
            "type": "custom",
            "schema": "strategy-tree.v1",
            "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
        },
    ],
)
def test_invalid_strategy_specs_raise_invalid_strategy(spec: dict[str, Any]) -> None:
    with pytest.raises(InvalidStrategyError) as info:
        validate_strategy(spec)
    assert info.value.code == "invalid_strategy"
    assert info.value.status == 400


def test_custom_strategy_rejects_too_many_steps_bad_sort_and_unsupported_fields() -> None:
    base = {
        "type": "custom",
        "schema": "strategy-tree.v1",
        "metric_versions": {"intelligence": "v1"},
    }
    too_many = {
        **base,
        "pipeline": [
            *[{"filter": {"fact": "intelligence", "op": ">=", "value": 0}} for _ in range(8)],
            {"sort": [{"fact": "intelligence", "order": "desc"}]},
        ],
    }
    with pytest.raises(InvalidStrategyError, match="at most 8"):
        validate_strategy(too_many)
    with pytest.raises(InvalidStrategyError, match="1-4"):
        validate_strategy({**base, "pipeline": [{"sort": []}]})
    with pytest.raises(InvalidStrategyError, match="1-4"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {
                        "sort": [
                            {"fact": "intelligence", "order": "desc"},
                            {"fact": "price", "order": "asc"},
                            {"fact": "cost-per-task", "order": "asc"},
                            {"fact": "time-per-task", "order": "asc"},
                            {"fact": "price", "order": "desc"},
                        ]
                    }
                ],
            }
        )
    with pytest.raises(InvalidStrategyError, match="unsupported"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {"filter": {"fact": "latency", "op": ">", "value": 1}},
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                ],
            }
        )
    with pytest.raises(InvalidStrategyError, match="sort must be the final"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                    {"filter": {"fact": "intelligence", "op": ">", "value": 1}},
                ],
            }
        )
    with pytest.raises(InvalidStrategyError, match="operator 'or'"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {"filter": {"or": []}},
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                ],
            }
        )


# ── Router evaluation and explain ───────────────────────────────────────────


def test_ordered_and_cheapest_and_highest_quality_routers(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    members = ["beta/smart", "alpha/fast", "gamma/tiny"]
    _set_env(
        monkeypatch,
        routers=[
            {"id": "router/ordered", "strategy": "ordered", "members": members},
            {"id": "router/cheapest", "strategy": "cheapest", "members": members},
            {"id": "router/quality", "strategy": "highest_quality", "members": members},
        ],
    )
    ordered = explain_router("router/ordered")
    assert [item["model"] for item in ordered["ranked"]] == members
    cheapest = explain_router("router/cheapest")
    assert cheapest["ranked"][0]["model"] == "gamma/tiny"
    quality = explain_router("router/quality")
    assert quality["ranked"][0]["model"] == "beta/smart"
    assert quality["strategy_digest"] == quality["strategy"]["digest"]
    assert len(quality["evidence_digest"]) == 64
    assert quality["metric_versions"]["intelligence"] == "benchmark-v1"
    assert quality["ranked"][0]["evidence"]


def test_custom_pipeline_explain_ranked_excluded_reasons_and_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _set_env(
        monkeypatch,
        strategies=[
            {
                "id": "smart-cheap",
                "type": "custom",
                "schema": "strategy-tree.v1",
                "metric_versions": {
                    "intelligence": "bench-v1",
                    "time-per-task": "latency-v1",
                },
                "pipeline": [
                    {"filter": {"fact": "intelligence", "op": ">=", "value": 60}},
                    {"filter": {"fact": "time-per-task", "op": "<=", "value": 200}},
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                ],
            }
        ],
        routers=[
            {
                "id": "router/smart-cheap",
                "strategy": "smart-cheap",
                "members": ["alpha/fast", "beta/smart", "gamma/tiny"],
            }
        ],
    )
    explanation = explain_router("router/smart-cheap")
    assert [item["model"] for item in explanation["ranked"]] == ["alpha/fast"]
    assert explanation["ranked"][0]["facts"]["intelligence"] == 70
    excluded = {item["model"]: item for item in explanation["excluded"]}
    assert excluded["beta/smart"]["reason"].startswith("time-per-task")
    assert excluded["beta/smart"]["actual"] == 800
    assert excluded["gamma/tiny"]["reason"].startswith("intelligence")
    assert excluded["gamma/tiny"]["actual"] == 50
    assert explanation["strategy"]["schema"] == "strategy-tree.v1"


def test_blended_price_weights_and_eligible_provider_price_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = [
        {
            "id": "alpha/chatty",
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "alpha",
                            "model": "chatty",
                            "input_price_per_1k": 0.1,
                            "output_price_per_1k": 5.0,
                        }
                    ]
                }
            },
        },
        {
            "id": "beta/quiet",
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "beta",
                            "model": "quiet",
                            "input_price_per_1k": 1.0,
                            "output_price_per_1k": 1.0,
                        }
                    ]
                }
            },
        },
    ]
    _set_env(
        monkeypatch,
        models=models,
        benchmarks=[
            {"model": "alpha/chatty", "intelligence": 80, "metric_versions": {"intelligence": "v"}},
            {"model": "beta/quiet", "intelligence": 80, "metric_versions": {"intelligence": "v"}},
        ],
        strategies=[
            {
                "id": "input-heavy",
                "type": "custom",
                "schema": "strategy-tree.v1",
                "metric_versions": {"intelligence": "v"},
                "price": {"input_weight": 0.9, "output_weight": 0.1},
                "pipeline": [{"sort": [{"fact": "price", "order": "asc"}]}],
            },
            {
                "id": "output-heavy",
                "type": "custom",
                "schema": "strategy-tree.v1",
                "metric_versions": {"intelligence": "v"},
                "price": {"input_weight": 0.1, "output_weight": 0.9},
                "pipeline": [{"sort": [{"fact": "price", "order": "asc"}]}],
            },
        ],
        routers=[
            {
                "id": "router/input",
                "strategy": "input-heavy",
                "members": ["alpha/chatty", "beta/quiet"],
            },
            {
                "id": "router/output",
                "strategy": "output-heavy",
                "members": ["alpha/chatty", "beta/quiet"],
            },
        ],
    )
    assert explain_router("router/input")["ranked"][0]["model"] == "alpha/chatty"
    assert explain_router("router/output")["ranked"][0]["model"] == "beta/quiet"

    # Provider allow narrows eligible providers before price semantics: the
    # member without that provider is excluded, not priced from ineligible
    # providers.
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "alpha/shared",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "alpha",
                                "model": "shared",
                                "input_price_per_1k": 0.01,
                                "output_price_per_1k": 0.01,
                            },
                            {
                                "provider": "beta",
                                "model": "shared",
                                "input_price_per_1k": 1.0,
                                "output_price_per_1k": 1.0,
                            },
                        ]
                    }
                },
            }
        ],
        benchmarks=[
            {"model": "alpha/shared", "intelligence": 80, "metric_versions": {"intelligence": "v"}}
        ],
        routers=[
            {
                "id": "router/price",
                "strategy": {
                    "type": "custom",
                    "schema": "strategy-tree.v1",
                    "pipeline": [{"sort": [{"fact": "price", "order": "asc"}]}],
                },
                "members": ["alpha/shared"],
            }
        ],
    )
    # Missing output price on the eligible provider excludes a blended-price member.
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "alpha/partial",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "alpha",
                                "model": "partial",
                                "input_price_per_1k": 0.1,
                            }
                        ]
                    }
                },
            }
        ],
        benchmarks=[{"model": "alpha/partial", "metric_versions": {"intelligence": "v"}}],
        routers=[
            {
                "id": "router/partial",
                "strategy": {
                    "type": "custom",
                    "schema": "strategy-tree.v1",
                    "pipeline": [{"sort": [{"fact": "price", "order": "asc"}]}],
                },
                "members": ["alpha/partial"],
            }
        ],
    )
    partial = explain_router("router/partial")
    assert partial["ranked"] == []
    assert partial["excluded"][0]["reasons"][0]["code"] == "price_unavailable"


def test_missing_benchmark_facts_exclude_members_and_404_when_none_qualify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch, benchmarks=[])
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/quality",
                "strategy": "highest_quality",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    explanation = explain_router("router/quality")
    assert explanation["ranked"] == []
    assert all(item["reason"] for item in explanation["excluded"])
    assert explanation["ranked"] == []
    from opengateway.catalogue import resolve_model

    with pytest.raises(ModelNotFoundError) as info:
        resolve_model("router/quality", request_body=CHAT)
    assert info.value.code == "model_not_found"
    # A missing benchmark means built-in quality routers are not callable.
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "og/most-intelligent", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_capability_eligibility_intersection(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    _set_env(
        monkeypatch,
        routes=[
            {
                "model": "alpha/fast",
                "primary": "alpha",
                "capabilities": {"tools": False},
            }
        ],
        routers=[
            {
                "id": "router/equal",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    explanation = explain_router(
        "router/equal",
        request_body={
            "model": "router/equal",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "x"}}],
        },
    )
    assert [item["model"] for item in explanation["ranked"]] == ["beta/smart"]
    excluded = {item["model"]: item for item in explanation["excluded"]}
    assert excluded["alpha/fast"]["reasons"][0]["reason"] == "tools_not_supported"


def test_context_window_prefilter_only_for_self_contained_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/ordered",
                "strategy": "ordered",
                "members": ["gamma/tiny", "beta/smart"],
            }
        ],
    )
    long_text = "x" * 2000  # > gamma/tiny 100 token window
    self_contained = {
        "model": "router/ordered",
        "messages": [{"role": "user", "content": long_text}],
    }
    assert is_self_contained_text_request(self_contained)
    allowed, estimated = context_window_allows(self_contained, 100)
    assert allowed is False
    assert estimated is not None and estimated > 100
    explanation = explain_router("router/ordered", request_body=self_contained)
    assert [item["model"] for item in explanation["ranked"]] == ["beta/smart"]
    assert explanation["excluded"][0]["model"] == "gamma/tiny"
    assert explanation["excluded"][0]["reasons"][0]["code"] == "context_window_exceeded"

    media = {
        "model": "router/ordered",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": long_text},
                    {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
                ],
            }
        ],
    }
    assert not is_self_contained_text_request(media)
    assert context_window_allows(media, 100) == (True, None)
    media_explanation = explain_router("router/ordered", request_body=media)
    assert [item["model"] for item in media_explanation["ranked"]] == [
        "gamma/tiny",
        "beta/smart",
    ]
    stored = {
        "model": "router/ordered",
        "previous_response_id": "resp_123",
        "messages": [{"role": "user", "content": long_text}],
    }
    assert not is_self_contained_text_request(stored)
    # Unknown window keeps the member.
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "gamma/tiny",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "gamma",
                                "model": "tiny",
                                "input_price_per_1k": 0.01,
                                "output_price_per_1k": 0.02,
                            }
                        ]
                    }
                },
            },
            {
                "id": "beta/smart",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "beta",
                                "model": "smart",
                                "input_price_per_1k": 1.0,
                                "output_price_per_1k": 2.0,
                            }
                        ],
                        "context_window": 128000,
                    }
                },
            },
        ],
    )
    keep_unknown = explain_router(
        "router/ordered",
        request_body={"messages": [{"role": "user", "content": long_text}]},
    )
    assert [item["model"] for item in keep_unknown["ranked"]][0] == "gamma/tiny"


def test_reasoning_effort_variant_benchmark_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(
        monkeypatch,
        benchmarks=[
            {
                "model": "alpha/fast",
                "dialect": "openai",
                "intelligence": 70,
                "metric_versions": {"intelligence": "bench-v1"},
            },
            {
                "model": "alpha/fast",
                "dialect": "openai",
                "reasoning_effort": "high",
                "intelligence": 99,
                "metric_versions": {"intelligence": "bench-v1-high"},
            },
            {
                "model": "beta/smart",
                "dialect": "openai",
                "intelligence": 90,
                "metric_versions": {"intelligence": "bench-v1"},
            },
        ],
    )
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/quality",
                "strategy": "highest_quality",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    default = explain_router("router/quality")
    assert default["ranked"][0]["model"] == "beta/smart"
    high = explain_router(
        "router/quality",
        request_body={"reasoning_effort": "high", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert high["ranked"][0]["model"] == "alpha/fast"
    assert high["ranked"][0]["facts"]["intelligence"] == 99
    assert high["metric_versions"]["intelligence"] == "benchmark-v1"


def test_key_access_filters_router_members(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/quality",
                "strategy": "highest_quality",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    explanation = explain_router("router/quality", key_models=["alpha/fast"])
    assert [item["model"] for item in explanation["ranked"]] == ["alpha/fast"]
    excluded = {item["model"]: item for item in explanation["excluded"]}
    assert excluded["beta/smart"]["reasons"][0]["code"] == "key_not_allowed"


# ── Built-in routers and CRUD ───────────────────────────────────────────────


def test_builtin_routers_rank_connected_benchmark_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROUTING_COST_CONSTRAINT", "1.0")
    _models_env(monkeypatch)
    assert explain_router("og/most-intelligent")["ranked"][0]["model"] == "beta/smart"
    assert explain_router("og/cheapest")["ranked"][0]["model"] == "gamma/tiny"
    assert explain_router("og/fastest")["ranked"][0]["model"] == "gamma/tiny"
    constrained = explain_router("og/cost-constrained")
    # gamma/tiny is cheap but below the default cost constraint only if its
    # task cost fits; it has both benchmark facts so it qualifies.
    assert constrained["ranked"]
    # Built-ins may be hidden or disabled but not edited or deleted.
    with pytest.raises(InvalidRequestError):
        update_router("og/cheapest", {"strategy": "ordered"})
    with pytest.raises(InvalidRequestError):
        delete_router("og/cheapest")
    hidden = set_builtin_router_state("og/cheapest", enabled=False, listed=False)
    assert hidden["enabled"] is False and hidden["listed"] is False
    assert explain_router("og/cheapest")["ranked"]
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "og/cheapest", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
    assert response.status_code == 404


def test_reserved_prefix_and_nested_routers_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    with pytest.raises(InvalidRequestError, match="reserved"):
        create_router({"id": "og/custom", "strategy": "ordered", "members": ["alpha/fast"]})
    create_router({"id": "router/one", "strategy": "ordered", "members": ["alpha/fast"]})
    with pytest.raises(InvalidRequestError, match="nested routers"):
        create_router(
            {
                "id": "router/two",
                "strategy": "ordered",
                "members": ["router/one", "alpha/fast"],
            }
        )


def test_router_and_strategy_crud_helpers_and_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    created_strategy = create_strategy(
        {
            "id": "quality-first",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "metric_versions": {"intelligence": "bench-v1"},
            "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
        }
    )
    assert created_strategy["id"] == "quality-first"
    assert any(item["id"] == "quality-first" for item in list_strategies())
    assert get_strategy("quality-first")["digest"] == created_strategy["digest"]
    updated = update_strategy(
        "quality-first",
        {"price": {"input_weight": 0.6, "output_weight": 0.4}},
    )
    assert updated["digest"] != created_strategy["digest"]
    with pytest.raises(InvalidStrategyError):
        create_strategy(
            {
                "id": "bad",
                "type": "custom",
                "schema": "strategy-tree.v1",
                "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
            }
        )

    created = create_router(
        {
            "id": "router/pick",
            "strategy": "quality-first",
            "members": ["alpha/fast", "beta/smart"],
            "aliases": ["pick"],
        }
    )
    assert created["id"] == "router/pick"
    assert any(item["id"] == "router/pick" for item in list_routers())
    assert get_router("pick")["id"] == "router/pick"
    edited = update_router("router/pick", {"members": ["beta/smart"]})
    assert edited["members"] == ["beta/smart"]
    with TestClient(app) as client:
        listed = client.get("/admin/v1/routers", headers=ROOT)
        assert listed.status_code == 200
        assert any(item["id"] == "router/pick" for item in listed.json()["routers"])
        explain = client.post(
            "/admin/v1/routers/router/pick/explain",
            json={"request": {"messages": [{"role": "user", "content": "hi"}]}},
            headers=ROOT,
        )
        assert explain.status_code == 200
        assert explain.json()["ranked"][0]["model"] == "beta/smart"
        public = client.post(
            "/v1/routers/router/pick/explain",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
        assert public.status_code == 200
        created_api = client.post(
            "/admin/v1/routers",
            json={"id": "router/api", "strategy": "ordered", "members": ["alpha/fast"]},
            headers=ROOT,
        )
        assert created_api.status_code == 201
        updated_api = client.put(
            "/admin/v1/routers/router/api",
            json={"members": ["beta/smart"]},
            headers=ROOT,
        )
        assert updated_api.status_code == 200
        deleted_api = client.delete("/admin/v1/routers/router/api", headers=ROOT)
        assert deleted_api.status_code == 200
        invalid = client.post(
            "/admin/v1/routers",
            json={
                "id": "router/bad",
                "strategy": {
                    "type": "custom",
                    "schema": "strategy-tree.v1",
                    "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
                },
                "members": ["alpha/fast"],
            },
            headers=ROOT,
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_strategy"
    assert delete_router("router/pick")["deleted"] is True
    assert delete_strategy("quality-first")["deleted"] is True


def test_router_config_in_models_json_and_chat_echoes_router_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _install_provider(monkeypatch, "beta", content="beta-answer")
    _set_env(
        monkeypatch,
        models=[
            {
                "id": "beta/smart",
                "routes": {
                    "openai": {
                        "providers": [
                            {
                                "provider": "beta",
                                "model": "upstream-smart",
                                "input_price_per_1k": 1.0,
                                "output_price_per_1k": 1.0,
                            }
                        ]
                    }
                },
            },
            {
                "id": "router/pick",
                "type": "router",
                "strategy": "ordered",
                "members": ["beta/smart"],
            },
        ],
        providers=[
            {"id": "beta", "module": "opengateway.providers.fake_beta", "requires_key": False}
        ],
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "router/pick", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )
        discovery = client.get("/v1/models", headers=ROOT)
    assert response.status_code == 200
    payload = response.json()
    assert payload["model"] == "router/pick"
    assert payload["choices"][0]["message"]["content"] == "beta-answer"
    ids = [row["id"] for row in discovery.json()["data"]]
    assert "router/pick" in ids
    row = next(item for item in discovery.json()["data"] if item["id"] == "router/pick")
    assert row["router"] is True
    assert row["members"] == ["beta/smart"]


def test_router_fallback_across_members_and_ordered_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _install_provider(monkeypatch, "alpha", outcomes=[httpx.ConnectError("down")])
    beta_calls = _install_provider(monkeypatch, "beta", content="beta-ok")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    envelope = handle_chat(
        CHAT,
        f"Bearer {ROOT_KEY}",
        "",
    )
    assert envelope["status"] == 200
    payload = json.loads(envelope["body"])
    assert payload["model"] == "router/pick"
    assert payload["choices"][0]["message"]["content"] == "beta-ok"
    assert beta_calls == [("beta", "smart")]


# ── Failover classification and attempt rules ───────────────────────────────


def _status_error(
    status: int, *, body: Any = None, message: str = "error"
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.example/v1/chat/completions")
    response = (
        httpx.Response(status, request=request, json=body)
        if body is not None
        else httpx.Response(status, request=request)
    )
    return httpx.HTTPStatusError(message, request=request, response=response)


def test_failover_failure_classes_are_structured_not_message_based() -> None:
    assert classify_failure(_status_error(429)) == "rate-limited"
    assert classify_failure(_status_error(504)) == "timeout"
    assert classify_failure(_status_error(503)) == "provider-unavailable"
    assert classify_failure(httpx.ReadTimeout("slow")) == "timeout"
    assert classify_failure(httpx.ConnectError("nope")) == "transport-error"
    assert classify_failure(httpx.RemoteProtocolError("reset")) == "transport-error"
    assert (
        classify_failure(
            _status_error(
                400,
                body={
                    "error": {
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
                message="rate limit exceeded please retry",
            )
        )
        == "context-length-exceeded"
    )
    # Message text alone never decides fallback.
    assert classify_failure(_status_error(400, message="rate limit exceeded")) is None
    assert classify_failure(_status_error(400, message="model not found")) is None
    assert classify_failure(_status_error(404, message="model not found")) is None
    # Status decides for ordinary transient statuses even with misleading text.
    assert (
        classify_failure(_status_error(500, message="invalid request: do not retry"))
        == "provider-unavailable"
    )
    # Structured 404 route/model errors fall back; private/provider resources do not.
    assert (
        classify_failure(
            _status_error(
                404, body={"error": {"code": "model_not_found", "type": "invalid_request_error"}}
            )
        )
        == "provider-unavailable"
    )
    assert (
        classify_failure(_status_error(404, body={"error": {"code": "route_not_found"}}))
        == "provider-unavailable"
    )
    assert (
        classify_failure(
            _status_error(404, body={"error": {"code": "private_model", "type": "not_found_error"}})
        )
        is None
    )
    assert (
        classify_failure(_status_error(404, body={"error": {"code": "resource_not_found"}})) is None
    )
    assert (
        classify_failure(_status_error(404, body={"error": {"code": "model_access_denied"}}))
        is None
    )


def test_router_fallback_on_context_length_and_not_on_private_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[
            _status_error(
                400,
                body={
                    "error": {
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
        ],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="larger-ok")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    envelope = handle_chat(CHAT, f"Bearer {ROOT_KEY}", "")
    assert envelope["status"] == 200
    assert json.loads(envelope["body"])["choices"][0]["message"]["content"] == "larger-ok"
    assert beta_calls == [("beta", "smart")]

    # Private/resource 404 must not fall back.
    _models_env(monkeypatch)
    alpha_calls = _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[
            _status_error(
                404,
                body={"error": {"type": "not_found_error", "code": "resource_not_found"}},
            )
        ],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="should-not-run")
    envelope = handle_chat(CHAT, f"Bearer {ROOT_KEY}", "")
    assert envelope["status"] == 502
    assert alpha_calls and not beta_calls


def test_max_native_attempts_cap_and_header_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    alpha_calls = _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[httpx.ConnectError("down"), httpx.ConnectError("down-2")],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="beta")
    gamma_calls = _install_provider(monkeypatch, "gamma", content="gamma")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart", "gamma/tiny"],
            }
        ],
    )
    monkeypatch.setenv("MAX_NATIVE_ATTEMPTS", "1")
    get_settings.cache_clear()
    assert validate_max_attempts(1) == 1
    with pytest.raises(InvalidRequestError):
        validate_max_attempts(0)
    with pytest.raises(InvalidRequestError):
        validate_max_attempts(17)
    assert parse_max_attempts_header("16") == 16
    assert parse_max_attempts_header(None) is None
    with pytest.raises(InvalidRequestError):
        parse_max_attempts_header("many")

    with TestClient(app) as client:
        disabled = client.post("/v1/chat/completions", json=CHAT, headers=ROOT)
        invalid_header = client.post(
            "/v1/chat/completions",
            json=CHAT,
            headers={**ROOT, "x-og-max-attempts": "17"},
        )
    assert disabled.status_code == 502
    assert alpha_calls and not beta_calls and not gamma_calls
    assert invalid_header.status_code == 400
    assert invalid_header.json()["error"]["code"] == "invalid_request"

    # Per-request header raises the cap for this request only.
    with TestClient(app) as client:
        retried = client.post(
            "/v1/chat/completions",
            json=CHAT,
            headers={**ROOT, "x-og-max-attempts": "2"},
        )
    assert retried.status_code == 200
    assert retried.json()["choices"][0]["message"]["content"] == "beta"
    assert beta_calls == [("beta", "smart")]
    assert not gamma_calls


def test_continuation_retries_same_provider_up_to_three_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    alpha_calls = _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[
            httpx.ConnectError("1"),
            httpx.ConnectError("2"),
            httpx.ConnectError("3"),
            httpx.ConnectError("4"),
        ],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="fallback")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    body = {
        "model": "router/pick",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "continue"},
        ],
    }
    assert is_continuation_request(body)
    envelope = handle_chat(body, f"Bearer {ROOT_KEY}", "")
    assert envelope["status"] == 200
    assert json.loads(envelope["body"])["choices"][0]["message"]["content"] == "fallback"
    assert len(alpha_calls) == 4
    assert beta_calls == [("beta", "smart")]

    # A non-continuation request does not retry the same provider.
    alpha_calls = _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[httpx.ConnectError("down")],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="fallback-2")
    envelope = handle_chat(
        {"model": "router/pick", "messages": [{"role": "user", "content": "hi"}]},
        f"Bearer {ROOT_KEY}",
        "",
    )
    assert envelope["status"] == 200
    assert alpha_calls == [("alpha", "fast")]
    assert beta_calls == [("beta", "smart")]


def test_continuation_retry_succeeds_on_same_provider_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    alpha_calls = _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[httpx.ConnectError("transient"), None],
        content="same-provider-ok",
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="fallback")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    body = {
        "model": "router/pick",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "continue"},
        ],
    }
    envelope = handle_chat(body, f"Bearer {ROOT_KEY}", "")
    assert envelope["status"] == 200
    assert json.loads(envelope["body"])["choices"][0]["message"]["content"] == "same-provider-ok"
    assert alpha_calls == [("alpha", "fast"), ("alpha", "fast")]
    assert not beta_calls


def test_stream_fallback_only_before_first_chunk_with_new_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[_status_error(429)],
    )
    _install_provider(monkeypatch, "beta", content="streamed-beta", stream_chunks=["beta"])
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    body = {
        "model": "router/pick",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
    assert response.status_code == 200
    assert '"content":"beta"' in response.text

    # Mid-stream failures never fall back.
    _models_env(monkeypatch)
    _install_provider(
        monkeypatch,
        "alpha",
        outcomes=[None],
        stream_chunks=["alpha"],
    )
    beta_calls = _install_provider(monkeypatch, "beta", content="beta", stream_chunks=["beta"])
    # Build a provider that yields one chunk then fails: override stream generator.
    from opengateway.providers.base import BaseProvider

    module_name = "opengateway.providers.fake_alpha"

    class MidStreamBoom(BaseProvider):
        async def chat(self, request: Any) -> Any:  # pragma: no cover
            raise NotImplementedError

        async def chat_stream(self, request: Any):
            yield json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": request.model,
                    "choices": [{"index": 0, "delta": {"content": "first"}, "finish_reason": None}],
                }
            )
            raise httpx.ReadTimeout("mid-stream")

        async def close(self) -> None:
            return None

    sys.modules[module_name].FakeProvider = MidStreamBoom  # type: ignore[attr-defined]
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
    assert response.status_code == 200
    assert "first" in response.text
    assert "upstream_error" in response.text
    assert not beta_calls


def test_router_chat_attempts_include_failure_class(monkeypatch: pytest.MonkeyPatch) -> None:
    _models_env(monkeypatch)
    _install_provider(monkeypatch, "alpha", outcomes=[_status_error(429)])
    _install_provider(monkeypatch, "beta", content="ok")
    _set_env(
        monkeypatch,
        routers=[
            {
                "id": "router/pick",
                "strategy": "ordered",
                "members": ["alpha/fast", "beta/smart"],
            }
        ],
    )
    attempts: list[dict[str, Any]] = []
    import asyncio

    from opengateway.mojo_bridge.routing import _targets_from_legacy

    body = {"model": "router/pick", "messages": [{"role": "user", "content": "hi"}]}
    from opengateway.catalogue import resolve_model

    resolved = resolve_model("router/pick", request_body=body)
    result, used = asyncio.run(
        chat_with_fallback(
            body,
            primary_module=resolved.targets[0].module,
            fallback_module=None,
            providers=resolved.targets,
            attempts=attempts,
        )
    )
    assert "ok" in json.dumps(result)
    assert used == "opengateway.providers.fake_beta"
    assert attempts[0]["failure_class"] == "rate-limited"
    assert attempts[1]["outcome"] == "success"
    assert _targets_from_legacy(body, "a", None)[0].provider == "a"


def test_strategy_filter_depth_and_unknown_fields_are_rejected() -> None:
    base = {
        "type": "custom",
        "schema": "strategy-tree.v1",
        "metric_versions": {"intelligence": "v1"},
    }
    nested: dict[str, Any] = {"fact": "intelligence", "op": ">=", "value": 0}
    for _ in range(20):
        nested = {"and": [nested]}
    with pytest.raises(InvalidStrategyError, match="depth"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {"filter": nested},
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                ],
            }
        )
    with pytest.raises(InvalidStrategyError, match="unsupported"):
        validate_strategy(
            {
                **base,
                "unexpected": True,
                "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
            }
        )
    with pytest.raises(InvalidStrategyError, match="unsupported"):
        validate_strategy(
            {
                **base,
                "pipeline": [
                    {"filter": {"fact": "intelligence", "op": ">", "value": 1, "extra": 2}},
                    {"sort": [{"fact": "intelligence", "order": "desc"}]},
                ],
            }
        )


def test_router_alias_collisions_and_delete_in_use_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _models_env(monkeypatch)
    with pytest.raises(InvalidRequestError, match="model id"):
        create_router(
            {
                "id": "router/collide-model",
                "strategy": "ordered",
                "members": ["alpha/fast"],
                "aliases": ["alpha/fast"],
            }
        )
    create_router(
        {
            "id": "router/alias-one",
            "strategy": "ordered",
            "members": ["alpha/fast"],
            "aliases": ["shared-alias"],
        }
    )
    with pytest.raises(InvalidRequestError, match="alias"):
        create_router(
            {
                "id": "router/alias-two",
                "strategy": "ordered",
                "members": ["alpha/fast"],
                "aliases": ["shared-alias"],
            }
        )
    with pytest.raises(InvalidRequestError, match="reserved|collides|alias"):
        create_router(
            {
                "id": "router/alias-builtin",
                "strategy": "ordered",
                "members": ["alpha/fast"],
                "aliases": ["og/quality-first"],
            }
        )

    create_strategy(
        {
            "id": "in-use-strategy",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "metric_versions": {"intelligence": "v1"},
            "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
        }
    )
    create_router(
        {
            "id": "router/uses-strategy",
            "strategy": "in-use-strategy",
            "members": ["alpha/fast"],
        }
    )
    with pytest.raises(InvalidRequestError, match="in use"):
        delete_strategy("in-use-strategy")
    delete_router("router/uses-strategy")
    assert delete_strategy("in-use-strategy")["deleted"] is True
