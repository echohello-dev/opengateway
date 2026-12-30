"""Atomic Redis RPM/TPM limiter and failure-policy tests."""

from __future__ import annotations

from typing import Any

import pytest

from opengateway.mojo_bridge import ratelimit
from opengateway.mojo_bridge.ratelimit import (
    _WEIGHTED_ADMIT_LUA,
    RedisRateLimiter,
    _weighted_allow,
    _weighted_window_admits,
)


class _EmulatedRedis:
    """Minimal in-memory emulation of the weighted-window Lua script."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def eval(
        self,
        script: str,
        numkeys: int,
        *args: Any,
    ) -> int:
        self.calls.append((script, numkeys, args))
        assert script == _WEIGHTED_ADMIT_LUA
        assert numkeys == 2
        curr_key, prev_key, limit_s, amount_s, elapsed_s, ttl_s = args
        limit = int(limit_s)
        amount = int(amount_s)
        elapsed = float(elapsed_s)
        previous = float(self.counts.get(prev_key, 0))
        current = float(self.counts.get(curr_key, 0))
        if not _weighted_window_admits(
            previous=previous,
            current=current,
            elapsed_fraction=elapsed,
            limit=limit,
            amount=amount,
        ):
            return 0
        updated = int(current) + amount
        self.counts[curr_key] = updated
        if updated == amount:
            self.ttls[curr_key] = int(ttl_s)
        return 1


@pytest.mark.asyncio
async def test_rejected_requests_are_not_counted_and_weighted_window_decays() -> None:
    redis = _EmulatedRedis()
    # Window 1, elapsed 0: limit 2 admits two requests.
    assert await _weighted_allow(
        redis, prefix="opengateway:ratelimit", key_id="vk", limit=2, amount=1, now=60.0
    )
    assert await _weighted_allow(
        redis, prefix="opengateway:ratelimit", key_id="vk", limit=2, amount=1, now=60.0
    )
    assert not await _weighted_allow(
        redis, prefix="opengateway:ratelimit", key_id="vk", limit=2, amount=1, now=60.0
    )
    # Rejected request must not have incremented the bucket.
    assert redis.counts["opengateway:ratelimit:vk:1"] == 2
    assert redis.ttls["opengateway:ratelimit:vk:1"] == 120

    # In window 2 (now=150s, elapsed=0.5), previous bucket decays: 2 -> 1.0.
    assert await _weighted_allow(
        redis, prefix="opengateway:ratelimit", key_id="vk", limit=2, amount=1, now=150.0
    )
    # Next request in same window: estimated 1.0 + 1 + 1 = 3 > 2 => reject.
    assert not await _weighted_allow(
        redis, prefix="opengateway:ratelimit", key_id="vk", limit=2, amount=1, now=150.0
    )
    assert redis.counts["opengateway:ratelimit:vk:2"] == 1
    assert redis.counts["opengateway:ratelimit:vk:1"] == 2


def test_weighted_window_admits_matches_lua_semantics() -> None:
    assert _weighted_window_admits(
        previous=2.0, current=0.0, elapsed_fraction=0.5, limit=2, amount=1
    )
    assert not _weighted_window_admits(
        previous=2.0, current=0.0, elapsed_fraction=0.25, limit=2, amount=1
    )
    assert _weighted_window_admits(
        previous=0.0, current=3.0, elapsed_fraction=0.0, limit=5, amount=2
    )
    assert not _weighted_window_admits(
        previous=0.0, current=4.0, elapsed_fraction=0.0, limit=5, amount=2
    )


def test_limiter_failure_mode_fail_open_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(self: RedisRateLimiter, key_id: str, limit: int) -> bool:
        raise RuntimeError("redis down")

    monkeypatch.setattr(RedisRateLimiter, "_allow", boom)
    monkeypatch.setattr(RedisRateLimiter, "_allow_tokens", boom)
    open_limiter = RedisRateLimiter("redis://localhost:6379", failure_mode="fail-open")
    assert open_limiter.failure_mode == "fail-open"
    assert open_limiter.allow("vk", 10) is True
    assert open_limiter.allow_tokens("vk", 1000, 10) is True

    closed_limiter = RedisRateLimiter("redis://localhost:6379", failure_mode="fail_closed")
    assert closed_limiter.failure_mode == "fail-closed"
    assert closed_limiter.allow("vk", 10) is False
    assert closed_limiter.allow_tokens("vk", 1000, 10) is False
    # Zero-token charge never consults Redis.
    assert closed_limiter.allow_tokens("vk", 1000, 0) is True


def test_get_limiter_reads_failure_mode_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.config import get_settings

    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379")
    monkeypatch.setenv("RATE_LIMIT_FAILURE_MODE", "fail-closed")
    get_settings.cache_clear()
    ratelimit.reset_limiter_cache()
    limiter = ratelimit.get_limiter()
    assert isinstance(limiter, RedisRateLimiter)
    assert limiter.failure_mode == "fail-closed"
    ratelimit.reset_limiter_cache()
    get_settings.cache_clear()


def test_invalid_failure_mode_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from opengateway.config import Settings

    monkeypatch.setenv("RATE_LIMIT_FAILURE_MODE", "maybe")
    with pytest.raises(ValidationError):
        Settings()
