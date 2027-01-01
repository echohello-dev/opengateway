"""Distributed rate limiting for the Mojo bridge.

Per-virtual-key weighted sliding-window RPM and TPM enforcement backed by
Redis. The Mojo-side ``RateLimit`` middleware (ADR-003 follow-up 3) is a
coarse process-level admission gate; this limiter is the per-key
counterpart: it enforces ``rpm_limit`` and ``tpm_limit`` on each virtual
key's ``AuthResult``. TPM admission charges a conservative estimate of
prompt tokens plus requested maximum output tokens.

Design notes:

- Weighted sliding window (current bucket + previous bucket decayed by
  elapsed fraction), not a naive fixed window. Admission and counter update
  run in one atomic Lua script so concurrent replicas cannot both pass at
  the boundary and rejected requests never increment a bucket (a rejected
  retry cannot extend its own lockout).
- One connection per check, same one-connection-per-call rationale as
  the virtual key store (see ``db.py``'s module docstring).
- Failure policy is configurable via ``RATE_LIMIT_FAILURE_MODE``:
  ``fail-open`` (default, log and admit) or ``fail-closed`` (log and
  reject with 429) when Redis is unreachable.
- Disabled when ``redis_url`` is unset or the key has no limit.

Testability seam: ``get_limiter`` is the single construction point;
tests monkeypatch it with an in-memory fake.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Protocol

from opengateway.async_utils import run_sync

logger = logging.getLogger("opengateway.mojo_bridge.ratelimit")

_limiter: RateLimiter | None = None
_limiter_initialised = False

# KEYS[1] = current bucket, KEYS[2] = previous bucket.
# ARGV[1] = limit, ARGV[2] = amount, ARGV[3] = elapsed fraction (0..1),
# ARGV[4] = bucket TTL seconds.
_WEIGHTED_ADMIT_LUA = """
local prev = tonumber(redis.call('GET', KEYS[2]) or '0')
local curr = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
local elapsed = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local estimated = prev * (1.0 - elapsed) + curr
if estimated + amount > limit then
  return 0
end
local updated = redis.call('INCRBY', KEYS[1], amount)
if updated == amount then
  redis.call('EXPIRE', KEYS[1], ttl)
end
return 1
""".strip()


def projected_sliding_window(
    prev_count: int,
    curr_count: int,
    elapsed_fraction: float,
    incoming: int = 0,
) -> float:
    """Weighted window: the previous minute decays as the current one elapses."""
    return prev_count * (1.0 - elapsed_fraction) + curr_count + incoming


class RateLimiter(Protocol):
    """Per-key admission check seam."""

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        """Return True if the request may proceed under ``rpm_limit``."""
        ...

    def allow_tokens(self, key_id: str, tpm_limit: int, tokens: int) -> bool:
        """Return True if ``tokens`` fit under ``tpm_limit`` this minute."""
        ...


def _weighted_window_admits(
    *,
    previous: float,
    current: float,
    elapsed_fraction: float,
    limit: int,
    amount: int,
) -> bool:
    """Pure admission predicate matching the Lua script semantics."""
    estimated = previous * (1.0 - elapsed_fraction) + current
    return estimated + amount <= limit


class RedisRateLimiter:
    """Weighted sliding-window per-key RPM and TPM via Redis."""

    def __init__(self, redis_url: str, *, failure_mode: str = "fail-open") -> None:
        self._redis_url = redis_url
        cleaned = failure_mode.strip().lower().replace("_", "-")
        self._failure_mode = "fail-closed" if cleaned in {"fail-closed", "closed"} else "fail-open"

    @property
    def failure_mode(self) -> str:
        return self._failure_mode

    def _on_failure(self, scope: str) -> bool:
        if self._failure_mode == "fail-closed":
            logger.warning(
                "redis %s check failed; rejecting request (fail-closed)", scope, exc_info=True
            )
            return False
        logger.warning("redis %s check failed; admitting request (fail-open)", scope, exc_info=True)
        return True

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        try:
            return run_sync(self._allow(key_id, rpm_limit))
        except Exception:
            return self._on_failure("rate-limit")

    def allow_tokens(self, key_id: str, tpm_limit: int, tokens: int) -> bool:
        if tokens <= 0:
            return True
        try:
            return run_sync(self._allow_tokens(key_id, tpm_limit, tokens))
        except Exception:
            return self._on_failure("tpm")

    async def _allow(self, key_id: str, rpm_limit: int) -> bool:
        import redis.asyncio as redis

        client = redis.from_url(self._redis_url)
        try:
            return await _weighted_allow(
                client,
                prefix="opengateway:ratelimit",
                key_id=key_id,
                limit=rpm_limit,
                amount=1,
            )
        finally:
            await client.aclose()

    async def _allow_tokens(self, key_id: str, tpm_limit: int, tokens: int) -> bool:
        import redis.asyncio as redis

        client = redis.from_url(self._redis_url)
        try:
            return await _weighted_allow(
                client,
                prefix="opengateway:ratelimit:tpm",
                key_id=key_id,
                limit=tpm_limit,
                amount=int(tokens),
            )
        finally:
            await client.aclose()


async def _weighted_allow(
    client: Any,
    *,
    prefix: str,
    key_id: str,
    limit: int,
    amount: int,
    now: float | None = None,
) -> bool:
    """Atomically admit and count one request/token charge.

    The Lua script reads both weighted buckets, checks whether the new
    amount fits, and increments the current bucket only when admitted.
    """
    current_time = time.time() if now is None else now
    window = int(current_time // 60)
    elapsed_fraction = (current_time % 60) / 60.0
    curr_bucket = f"{prefix}:{key_id}:{window}"
    prev_bucket = f"{prefix}:{key_id}:{window - 1}"
    evaluator = getattr(client, "eval", None)
    if callable(evaluator):
        result = await evaluator(
            _WEIGHTED_ADMIT_LUA,
            2,
            curr_bucket,
            prev_bucket,
            str(int(limit)),
            str(int(amount)),
            f"{elapsed_fraction:.12f}",
            "120",
        )
        return bool(int(result) == 1)
    # Compatibility path for lightweight test doubles that only implement the
    # plain Redis commands. Production clients always use the atomic script.
    prev_raw = await client.get(prev_bucket)
    prev_count = int(prev_raw) if prev_raw else 0
    if prefix.endswith(":tpm"):
        curr_raw = await client.get(curr_bucket)
        curr_count = int(curr_raw) if curr_raw else 0
        projected = projected_sliding_window(
            prev_count, curr_count, elapsed_fraction, max(int(amount), 0)
        )
        if projected > limit or amount <= 0:
            return bool(projected <= limit)
        await client.incrby(curr_bucket, int(amount))
        if curr_raw is None:
            await client.expire(curr_bucket, 120)
        return True
    curr_count = await client.incr(curr_bucket)
    if curr_count == 1:
        await client.expire(curr_bucket, 120)
    estimated = projected_sliding_window(prev_count, curr_count, elapsed_fraction)
    return bool(estimated <= limit)


def get_limiter() -> RateLimiter | None:
    """Return the configured limiter, or ``None`` when Redis is unset."""
    global _limiter, _limiter_initialised
    if _limiter_initialised:
        return _limiter
    _limiter_initialised = True

    from opengateway.config import get_settings

    settings = get_settings()
    url = settings.redis_url
    if not url:
        logger.info("no redis_url configured; distributed rate limiting disabled")
        _limiter = None
        return None
    failure_mode = str(getattr(settings, "rate_limit_failure_mode", "fail-open"))
    logger.info("rate limiter: redis weighted sliding window (%s)", failure_mode)
    _limiter = RedisRateLimiter(str(url), failure_mode=failure_mode)
    return _limiter


def reset_limiter_cache() -> None:
    """Drop the cached limiter. Used by tests after monkeypatching settings."""
    global _limiter, _limiter_initialised
    _limiter = None
    _limiter_initialised = False
