"""Micro-benchmark for hot-path catalogue/router/settings caches.

Run with ``pixi run python scripts/bench_hotpath.py``. Numbers are
indicative single-process timings, not a CI gate; the regression tests in
``tests/test_hotpath_cache.py`` pin cache hits, invalidation and atomic
swapping behaviour.
"""

from __future__ import annotations

import json
import os
import sys
import timeit
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> None:
    os.environ.setdefault(
        "ROUTES_JSON",
        json.dumps(
            [
                {
                    "model": f"bench-{index}",
                    "primary": "openai",
                    "fallback": "anthropic",
                    "input_price_per_1k": 0.0025,
                    "output_price_per_1k": 0.01,
                }
                for index in range(10)
            ]
        ),
    )
    from opengateway.catalogue import build_catalogue, get_catalogue
    from opengateway.config import get_settings, reload_settings
    from opengateway.mojo_bridge.routing import reset_route_cache, resolve_route
    from opengateway.routers import (
        _load_router_definitions_uncached,
        load_router_definitions,
        reset_router_cache,
    )

    settings = reload_settings()
    get_catalogue(settings)
    resolve_route("bench-0")
    load_router_definitions(settings)

    loops = 2000
    results: dict[str, Any] = {
        "catalogue_build_fresh_us": timeit.timeit(lambda: build_catalogue(settings), number=loops)
        / loops
        * 1e6,
        "catalogue_cached_us": timeit.timeit(lambda: get_catalogue(settings), number=loops)
        / loops
        * 1e6,
        "router_defs_fresh_us": timeit.timeit(
            lambda: _load_router_definitions_uncached(settings), number=200
        )
        / 200
        * 1e6,
        "router_defs_cached_us": timeit.timeit(
            lambda: load_router_definitions(settings), number=loops
        )
        / loops
        * 1e6,
        "settings_cached_us": timeit.timeit(get_settings, number=loops) / loops * 1e6,
    }
    reset_route_cache()
    resolve_route("bench-0")
    results["resolve_route_cached_us"] = (
        timeit.timeit(lambda: resolve_route("bench-0"), number=loops) / loops * 1e6
    )
    reset_router_cache()
    print(json.dumps({key: round(value, 3) for key, value in results.items()}, indent=2))


if __name__ == "__main__":
    main()
