"""Process-local hot-path cache invalidation and config reload hooks.

Catalogue, router definitions, route resolution and parsed key-pool
configuration are cached per process to keep request handling free of
per-request rebuilds. Every cache key embeds :func:`hotpath_generation`;
call :func:`invalidate_hotpath_caches` (or :func:`reload_settings`) after a
configuration reload or control-plane mutation so subsequent requests
observe an atomic refreshed snapshot.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from typing import Any

_LOCK = threading.RLock()
_GENERATION = 0
_INVALIDATORS: list[Callable[[], None]] = []


def hotpath_generation() -> int:
    """Return the monotonic generation used to key process-local caches."""
    with _LOCK:
        return _GENERATION


def register_invalidator(callback: Callable[[], None]) -> None:
    """Register a zero-argument callback run on explicit cache invalidation."""
    with _LOCK:
        if callback not in _INVALIDATORS:
            _INVALIDATORS.append(callback)


def invalidate_hotpath_caches() -> int:
    """Bump the cache generation and run registered invalidators."""
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        callbacks = list(_INVALIDATORS)
        generation = _GENERATION
    for callback in callbacks:
        with contextlib.suppress(
            Exception
        ):  # pragma: no cover - invalidation must never break requests
            callback()
    return generation


def reload_settings() -> Any:
    """Clear the cached settings snapshot and all derived hot-path caches."""
    from opengateway.config import get_settings

    get_settings.cache_clear()
    invalidate_hotpath_caches()
    return get_settings()


def hotpath_cache_stats() -> dict[str, Any]:
    """Small inspection helper used by tests and benchmarks."""
    from opengateway import catalogue, routers

    return {
        "generation": hotpath_generation(),
        "catalogue_cache": catalogue.catalogue_cache_info(),
        "router_definitions_cache": routers.router_cache_info(),
    }


def reset_hotpath_state() -> None:
    """Clear caches and reset generation. Intended for tests."""
    global _GENERATION
    with _LOCK:
        _GENERATION = 0
    invalidate_hotpath_caches()
