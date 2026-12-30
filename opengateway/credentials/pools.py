"""Provider key-pool configuration loading, selection and health state.

Pools are configured from a YAML/JSON file (``PROVIDER_KEY_POOLS_FILE``) or
inline JSON (``PROVIDER_KEY_POOLS_JSON``). Entries reference credential
names resolved through the same store-over-environment precedence as a
single provider key.

Selection is workspace-aware and strategy-driven:

- ``fill-first``: use the first eligible entry, falling through while an
  entry is cooling down.
- ``rotate``: round-robin across eligible entries.
- ``weighted``: weighted random selection over eligible entries using each
  entry's configured finite non-negative ``weight`` (zero-weight entries are
  used only when no positive-weight entry remains; all-zero falls back to
  uniform).
- ``health-aware``: weighted selection where each entry's weight is scaled
  by its recent success rate so failing entries receive less traffic.

Optional ``affinity_key`` (scoped to the caller workspace) keeps
prompt-cache/session continuations on the same healthy pool entry until the
binding expires or the entry fails.

Health state is process-local and deliberately small: a retryable
credential failure starts a cooldown for that entry and bumps the pool's
health generation; a success clears a cooldown and bumps the generation
when health changed. Each generation change lets callers invalidate
cached resolution state without coupling to the pool internals.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from opengateway.credentials.models import KeyPool, KeyPoolEntry


class KeyPoolConfigurationError(Exception):
    """Key-pool configuration is invalid or cannot be loaded."""


def _parse_pool_document(data: Any, *, source: str) -> list[KeyPool]:
    if isinstance(data, dict):
        data = data.get("key_pools", data.get("pools"))
        if data is None:
            raise KeyPoolConfigurationError(
                f"{source}: expected a list of key pools or a 'key_pools' list"
            )
    if not isinstance(data, list):
        raise KeyPoolConfigurationError(f"{source}: key pools must be a list")
    pools: list[KeyPool] = []
    seen_providers: set[str] = set()
    for item in data:
        try:
            pool = KeyPool.model_validate(item)
        except ValidationError as exc:
            raise KeyPoolConfigurationError(f"{source}: invalid key pool: {exc}") from exc
        if pool.provider in seen_providers:
            raise KeyPoolConfigurationError(
                f"{source}: duplicate key pool for provider {pool.provider}"
            )
        seen_providers.add(pool.provider)
        pools.append(pool)
    return pools


def parse_key_pools_text(text: str, *, source: str = "PROVIDER_KEY_POOLS") -> list[KeyPool]:
    """Parse YAML or JSON key-pool configuration text."""
    stripped = text.strip()
    if not stripped:
        return []
    data: Any
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - PyYAML is a dependency
            raise KeyPoolConfigurationError(
                f"{source}: YAML support requires PyYAML; use JSON instead"
            ) from exc
        try:
            data = yaml.safe_load(stripped)
        except Exception as exc:
            raise KeyPoolConfigurationError(f"{source}: invalid YAML/JSON: {exc}") from exc
    return _parse_pool_document(data, source=source)


def load_key_pools(
    *,
    inline: list[KeyPool] | list[dict[str, Any]] | None = None,
    file_path: str | None = None,
) -> list[KeyPool]:
    """Load and validate pools from inline settings and/or a YAML/JSON file."""
    pools: list[KeyPool] = []
    if inline:
        pools.extend(
            _parse_pool_document(
                [pool.model_dump() if isinstance(pool, KeyPool) else pool for pool in inline],
                source="PROVIDER_KEY_POOLS_JSON",
            )
        )
    if file_path:
        path = Path(file_path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise KeyPoolConfigurationError(
                f"key-pool config file is not readable: {path}"
            ) from exc
        file_pools = parse_key_pools_text(text, source=str(path))
        existing = {pool.provider for pool in pools}
        for pool in file_pools:
            if pool.provider in existing:
                raise KeyPoolConfigurationError(
                    f"duplicate key pool for provider {pool.provider} (inline and file)"
                )
            existing.add(pool.provider)
            pools.append(pool)
    return pools


@dataclass
class _EntryHealth:
    cooldown_until: float = 0.0
    failures: int = 0
    successes: int = 0
    consecutive_failures: int = 0
    generation: int = 0
    samples: deque[tuple[float, bool]] = field(default_factory=deque)


@dataclass
class _PoolState:
    config_key: str
    cursor: int = 0
    generation: int = 0
    entries: dict[str, _EntryHealth] = field(default_factory=dict)
    affinity: dict[str, tuple[str, float]] = field(default_factory=dict)


class KeyPoolManager:
    """Process-local key-pool selector and health tracker."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._rng = rng
        self._lock = threading.Lock()
        self._states: dict[str, _PoolState] = {}

    def _state_for(self, pool: KeyPool) -> _PoolState:
        config_key = pool.model_dump_json()
        state = self._states.get(pool.provider)
        if state is None or state.config_key != config_key:
            state = _PoolState(
                config_key=config_key,
                entries={entry.id: _EntryHealth() for entry in pool.entries},
            )
            self._states[pool.provider] = state
        else:
            for entry in pool.entries:
                state.entries.setdefault(entry.id, _EntryHealth())
        return state

    def _expire_cooldowns(self, pool: KeyPool, state: _PoolState, now: float) -> None:
        for entry in pool.entries:
            health = state.entries[entry.id]
            if health.cooldown_until and health.cooldown_until <= now:
                health.cooldown_until = 0.0
                health.generation += 1
                state.generation += 1

    def _prune_samples(self, pool: KeyPool, health: _EntryHealth, now: float) -> None:
        if pool.failure_window_seconds <= 0:
            return
        cutoff = now - pool.failure_window_seconds
        while health.samples and health.samples[0][0] < cutoff:
            health.samples.popleft()

    def _failure_rate(self, pool: KeyPool, health: _EntryHealth, now: float) -> float:
        self._prune_samples(pool, health, now)
        total = len(health.samples)
        if total == 0:
            return 0.0
        failures = sum(1 for _ts, ok in health.samples if not ok)
        return failures / total

    def _health_factor(self, pool: KeyPool, health: _EntryHealth, now: float) -> float:
        failure_rate = self._failure_rate(pool, health, now)
        if failure_rate <= 0:
            return 1.0
        if failure_rate >= pool.failure_rate_threshold:
            return 0.05
        return max(0.05, 1.0 - failure_rate)

    def _eligible_entries(
        self,
        pool: KeyPool,
        state: _PoolState,
        *,
        workspace_id: str | None,
        credential_available: Callable[[str], bool],
        exclude_ids: set[str] | None = None,
    ) -> list[tuple[int, KeyPoolEntry]]:
        now = self._clock()
        self._expire_cooldowns(pool, state, now)
        excluded = exclude_ids or set()
        eligible: list[tuple[int, KeyPoolEntry]] = []
        for index, entry in enumerate(pool.entries):
            if entry.id in excluded:
                continue
            if not entry.allows_workspace(workspace_id):
                continue
            if state.entries[entry.id].cooldown_until > now:
                continue
            if not credential_available(entry.credential):
                continue
            eligible.append((index, entry))
        return eligible

    def _affinity_binding_key(self, workspace_id: str | None, affinity_key: str) -> str:
        return f"{workspace_id or '-'}:{affinity_key}"

    def _select_weighted(
        self,
        pool: KeyPool,
        state: _PoolState,
        eligible: list[tuple[int, KeyPoolEntry]],
        *,
        health_aware: bool,
        now: float,
        rng: random.Random | None = None,
    ) -> tuple[int, KeyPoolEntry]:
        generator = rng or self._rng or random
        weights: list[float] = []
        for _index, entry in eligible:
            weight = max(0.0, float(entry.weight))
            if health_aware:
                factor = self._health_factor(pool, state.entries[entry.id], now)
                weight *= factor
            weights.append(weight)
        total = sum(weights)
        if total <= 0:
            return generator.choice(eligible)
        target = generator.random() * total
        cumulative = 0.0
        for candidate, weight in zip(eligible, weights, strict=True):
            if weight <= 0:
                continue
            cumulative += weight
            if target <= cumulative:
                return candidate
        return eligible[-1]

    def select(
        self,
        pool: KeyPool,
        *,
        workspace_id: str | None,
        credential_available: Callable[[str], bool],
        advance: bool = True,
        exclude_ids: set[str] | None = None,
        affinity_key: str | None = None,
        rng: random.Random | None = None,
    ) -> KeyPoolEntry | None:
        """Return the next eligible entry, or ``None`` when none are healthy."""
        with self._lock:
            state = self._state_for(pool)
            eligible = self._eligible_entries(
                pool,
                state,
                workspace_id=workspace_id,
                credential_available=credential_available,
                exclude_ids=exclude_ids,
            )
            if not eligible:
                return None
            now = self._clock()
            if affinity_key:
                binding_key = self._affinity_binding_key(workspace_id, affinity_key)
                binding = state.affinity.get(binding_key)
                if binding is not None:
                    entry_id, expires_at = binding
                    if expires_at <= now:
                        state.affinity.pop(binding_key, None)
                    else:
                        for _index, entry in eligible:
                            if entry.id == entry_id:
                                return entry
                        state.affinity.pop(binding_key, None)
            if pool.strategy == "fill-first":
                return eligible[0][1]
            if pool.strategy in {"weighted", "health-aware"}:
                return self._select_weighted(
                    pool,
                    state,
                    eligible,
                    health_aware=pool.strategy == "health-aware",
                    now=now,
                    rng=rng,
                )[1]
            # rotate
            count = len(pool.entries)
            start = state.cursor % count
            chosen: tuple[int, KeyPoolEntry] | None = None
            for offset in range(count):
                index = (start + offset) % count
                for eligible_index, entry in eligible:
                    if eligible_index == index:
                        chosen = (eligible_index, entry)
                        break
                if chosen is not None:
                    break
            if chosen is None:
                return None
            if advance:
                state.cursor = (chosen[0] + 1) % count
            return chosen[1]

    def has_eligible(
        self,
        pool: KeyPool,
        *,
        workspace_id: str | None,
        credential_available: Callable[[str], bool],
        exclude_ids: set[str] | None = None,
    ) -> bool:
        with self._lock:
            state = self._state_for(pool)
            return bool(
                self._eligible_entries(
                    pool,
                    state,
                    workspace_id=workspace_id,
                    credential_available=credential_available,
                    exclude_ids=exclude_ids,
                )
            )

    def record_failure(
        self,
        pool: KeyPool,
        entry_id: str,
        *,
        retryable: bool = True,
        affinity_key: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        """Record an entry failure. Retryable failures start a cooldown."""
        with self._lock:
            state = self._state_for(pool)
            health = state.entries.get(entry_id)
            if health is None:
                return
            now = self._clock()
            health.failures += 1
            health.consecutive_failures += 1
            health.samples.append((now, False))
            self._prune_samples(pool, health, now)
            if affinity_key:
                binding_key = self._affinity_binding_key(workspace_id, affinity_key)
                binding = state.affinity.get(binding_key)
                if binding is not None and binding[0] == entry_id:
                    state.affinity.pop(binding_key, None)
            for key, (bound_entry, _expires) in list(state.affinity.items()):
                if bound_entry == entry_id:
                    state.affinity.pop(key, None)
            if retryable and pool.cooldown_seconds > 0:
                new_until = now + pool.cooldown_seconds
                if new_until > health.cooldown_until:
                    health.cooldown_until = new_until
                    health.generation += 1
                    state.generation += 1
            else:
                health.generation += 1
                state.generation += 1

    def record_success(
        self,
        pool: KeyPool,
        entry_id: str,
        *,
        affinity_key: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        with self._lock:
            state = self._state_for(pool)
            health = state.entries.get(entry_id)
            if health is None:
                return
            now = self._clock()
            health.successes += 1
            health.consecutive_failures = 0
            health.samples.append((now, True))
            self._prune_samples(pool, health, now)
            if affinity_key and pool.affinity_ttl_seconds > 0:
                binding_key = self._affinity_binding_key(workspace_id, affinity_key)
                state.affinity[binding_key] = (
                    entry_id,
                    now + pool.affinity_ttl_seconds,
                )
            if health.cooldown_until:
                health.cooldown_until = 0.0
                health.generation += 1
                state.generation += 1

    def snapshot(
        self,
        pools: list[KeyPool],
        *,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Secret-free health view for management endpoints."""
        result: list[dict[str, Any]] = []
        with self._lock:
            now = self._clock()
            for pool in pools:
                state = self._state_for(pool)
                self._expire_cooldowns(pool, state, now)
                entries: list[dict[str, Any]] = []
                for entry in pool.entries:
                    health = state.entries[entry.id]
                    cooling = health.cooldown_until > now
                    entries.append(
                        {
                            "id": entry.id,
                            "credential": entry.credential,
                            "availability": entry.availability,
                            "weight": entry.weight,
                            "available_for_workspace": entry.allows_workspace(workspace_id),
                            "cooling_down": cooling,
                            "cooldown_remaining_seconds": (
                                max(0.0, health.cooldown_until - now) if cooling else 0.0
                            ),
                            "failures": health.failures,
                            "successes": health.successes,
                            "consecutive_failures": health.consecutive_failures,
                            "failure_rate": round(self._failure_rate(pool, health, now), 4),
                            "health_generation": health.generation,
                        }
                    )
                result.append(
                    {
                        "provider": pool.provider,
                        "strategy": pool.strategy,
                        "cooldown_seconds": pool.cooldown_seconds,
                        "failure_rate_threshold": pool.failure_rate_threshold,
                        "min_requests": pool.min_requests,
                        "affinity_ttl_seconds": pool.affinity_ttl_seconds,
                        "health_generation": state.generation,
                        "entries": entries,
                    }
                )
        return result

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


_pool_manager = KeyPoolManager()


def get_pool_manager() -> KeyPoolManager:
    return _pool_manager


def reset_pool_manager() -> None:
    _pool_manager.reset()
