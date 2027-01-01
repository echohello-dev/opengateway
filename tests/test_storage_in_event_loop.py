"""Sync storage calls must work when FastAPI makes them from its event loop.

``asyncio.run`` raises inside a running loop. The key store logged and
dropped usage, and the limiter treated it as a Redis outage and failed open.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from opengateway.mojo_bridge.db import PostgresVirtualKeyStore
from opengateway.mojo_bridge.ratelimit import RedisRateLimiter


def _in_loop(call: Any) -> Any:
    async def run() -> Any:
        return call()

    return asyncio.run(run())


def test_key_store_runs_inside_an_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def lookup(_self: Any, key_hash: str) -> None:
        seen.append(key_hash)

    async def usage(_self: Any, key_id: str, _total: int) -> None:
        seen.append(key_id)

    async def rehash(_self: Any, key_id: str, _old: str, _new: str) -> None:
        seen.append(f"rehash:{key_id}")

    monkeypatch.setattr(PostgresVirtualKeyStore, "_lookup", lookup)
    monkeypatch.setattr(PostgresVirtualKeyStore, "_record_usage", usage)
    monkeypatch.setattr(PostgresVirtualKeyStore, "_update_key_hash", rehash)
    store = PostgresVirtualKeyStore("postgresql://example.invalid/db")

    assert _in_loop(lambda: store.lookup("hash")) is None
    _in_loop(lambda: store.record_usage("vk", 5))
    _in_loop(lambda: store.update_key_hash("vk", "old", "new"))

    assert seen == ["hash", "vk", "rehash:vk"]


@pytest.mark.parametrize("method", ["allow", "allow_tokens"])
def test_limiter_denies_inside_an_event_loop(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(RedisRateLimiter, f"_{method}", deny)
    limiter = RedisRateLimiter("redis://example.invalid/0")
    args = ("vk", 1) if method == "allow" else ("vk", 1, 5)

    assert _in_loop(lambda: getattr(limiter, method)(*args)) is False
