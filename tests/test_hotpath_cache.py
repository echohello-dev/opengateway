"""Hot-path settings/catalogue/router/provider-resolution cache tests."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from opengateway import catalogue, routers
from opengateway.credentials.service import CredentialService
from opengateway.hotpath import (
    hotpath_cache_stats,
    hotpath_generation,
    invalidate_hotpath_caches,
    reload_settings,
)


def _setup_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps(
            [
                {
                    "model": "gpt-4o",
                    "primary": "openai",
                    "fallback": "anthropic",
                    "input_price_per_1k": 0.0025,
                    "output_price_per_1k": 0.01,
                }
            ]
        ),
    )


def test_catalogue_is_cached_and_invalidated_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.config import get_settings

    _setup_routes(monkeypatch)
    get_settings.cache_clear()
    catalogue.reset_catalogue_cache()
    first = catalogue.get_catalogue()
    second = catalogue.get_catalogue()
    assert first is second
    info = catalogue.catalogue_cache_info()
    assert info["hits"] >= 1

    # Runtime provider-order mutation bumps the generation.
    catalogue.set_provider_order("gpt-4o", "openai", ["anthropic", "openai"])
    third = catalogue.get_catalogue()
    assert third is not first
    catalogue.clear_runtime_overrides()
    fourth = catalogue.get_catalogue()
    assert fourth is not third


def test_settings_are_cached_and_reload_invalidates_derived_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.config import get_settings

    monkeypatch.setenv("OPENAI_API_KEY", "sk-one")
    get_settings.cache_clear()
    first = get_settings()
    assert get_settings() is first
    monkeypatch.setenv("OPENAI_API_KEY", "sk-two")
    assert get_settings().openai_api_key == "sk-one"
    second = reload_settings()
    assert second is not first
    assert second.openai_api_key == "sk-two"


def test_router_definitions_cache_and_mutation_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.config import get_settings

    _setup_routes(monkeypatch)
    get_settings.cache_clear()
    routers.reset_router_cache()
    settings = get_settings()
    first = routers.load_router_definitions(settings)
    second = routers.load_router_definitions(settings)
    assert first is second
    router_info = routers.router_cache_info()
    assert router_info["hits"] >= 1
    before = hotpath_generation()
    routers.create_strategy(
        {
            "id": "cache-test-strategy",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "metric_versions": {"intelligence": "v1"},
            "pipeline": [{"sort": [{"fact": "intelligence", "order": "desc"}]}],
        }
    )
    assert hotpath_generation() > before
    after = routers.load_router_definitions(settings)
    assert after is not first
    routers.delete_strategy("cache-test-strategy")


def test_route_resolution_cache_hits_and_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.config import get_settings
    from opengateway.mojo_bridge.routing import (
        reset_route_cache,
        resolve_route,
        route_cache_info,
    )

    _setup_routes(monkeypatch)
    get_settings.cache_clear()
    reset_route_cache()
    first = resolve_route("gpt-4o")
    second = resolve_route("gpt-4o")
    assert first == second
    assert route_cache_info()["hits"] >= 1
    invalidate_hotpath_caches()
    resolve_route("gpt-4o")
    info = route_cache_info()
    assert info["misses"] >= 2


def test_key_pool_parsing_cached_and_invalidated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.config import get_settings
    from opengateway.credentials import pools as pools_module
    from opengateway.credentials import service as service_module

    monkeypatch.setenv(
        "PROVIDER_KEY_POOLS_JSON",
        json.dumps(
            [
                {
                    "provider": "openai",
                    "strategy": "weighted",
                    "entries": [{"id": "a", "credential": "OPENAI_API_KEY", "weight": 2}],
                }
            ]
        ),
    )
    get_settings.cache_clear()
    invalidate_hotpath_caches()
    service = CredentialService(get_settings())
    calls = {"count": 0}
    original = pools_module.load_key_pools

    def counting_load(**kwargs: Any) -> Any:
        calls["count"] += 1
        return original(**kwargs)

    monkeypatch.setattr(service_module, "load_key_pools", counting_load)
    first = service.key_pools()
    second = service.key_pools()
    assert first is second
    assert calls["count"] == 1
    invalidate_hotpath_caches()
    third = service.key_pools()
    assert third is not first
    assert calls["count"] == 2


def test_concurrent_catalogue_reads_and_invalidation_are_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.config import get_settings

    _setup_routes(monkeypatch)
    get_settings.cache_clear()
    errors: list[BaseException] = []
    observed: set[int] = set()

    def reader() -> None:
        for _ in range(150):
            try:
                cat = catalogue.get_catalogue()
                observed.add(len(cat.entries))
                entry = cat.find("gpt-4o")
                if entry is not None:
                    assert entry.routes["openai"].providers
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

    def writer() -> None:
        for _ in range(50):
            invalidate_hotpath_caches()

    threads = [threading.Thread(target=reader) for _ in range(4)] + [
        threading.Thread(target=writer)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert observed == {1}


def test_hotpath_cache_stats_exposes_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.config import get_settings

    _setup_routes(monkeypatch)
    get_settings.cache_clear()
    catalogue.get_catalogue()
    stats = hotpath_cache_stats()
    assert "generation" in stats
    assert "catalogue_cache" in stats
    assert "router_definitions_cache" in stats
