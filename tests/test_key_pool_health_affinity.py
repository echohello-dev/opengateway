"""Weighted/health-aware key-pool selection and session affinity tests."""

from __future__ import annotations

import pytest

from opengateway.credentials.models import KeyPool, KeyPoolEntry
from opengateway.credentials.pools import KeyPoolManager, parse_key_pools_text


def _available(_name: str) -> bool:
    return True


def _pool(yaml: str) -> KeyPool:
    return parse_key_pools_text(yaml)[0]


def test_weighted_strategy_validates_weights_and_respects_zero_weights() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: weighted
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
        weight: 0
      - id: b
        credential: OPENAI_API_KEY_B
        weight: 2.5
"""
    )
    manager = KeyPoolManager(clock=lambda: 0.0)
    selections = [
        manager.select(pool, workspace_id=None, credential_available=_available) for _ in range(20)
    ]
    assert all(entry is not None and entry.id == "b" for entry in selections)

    all_zero = _pool(
        """
key_pools:
  - provider: anthropic
    strategy: weighted
    entries:
      - id: a
        credential: ANTHROPIC_API_KEY_A
        weight: 0
      - id: b
        credential: ANTHROPIC_API_KEY_B
        weight: 0
"""
    )
    manager2 = KeyPoolManager(clock=lambda: 0.0)
    seen = {
        entry.id
        for entry in (
            manager2.select(all_zero, workspace_id=None, credential_available=_available)
            for _ in range(40)
        )
        if entry is not None
    }
    assert seen == {"a", "b"}

    with pytest.raises(ValueError):
        KeyPoolEntry(id="x", credential="OPENAI_API_KEY_X", weight=-1)
    with pytest.raises(ValueError):
        KeyPoolEntry(id="x", credential="OPENAI_API_KEY_X", weight=float("inf"))


def test_weighted_selection_skips_cooling_entries() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: weighted
    cooldown_seconds: 30
    entries:
      - id: heavy
        credential: OPENAI_API_KEY_A
        weight: 100
      - id: backup
        credential: OPENAI_API_KEY_B
        weight: 1
"""
    )
    manager = KeyPoolManager(clock=lambda: 0.0)
    manager.record_failure(pool, "heavy", retryable=True)
    for _ in range(10):
        selected = manager.select(pool, workspace_id=None, credential_available=_available)
        assert selected is not None and selected.id == "backup"


def test_health_aware_strategy_downweights_failing_entry() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: health-aware
    failure_rate_threshold: 0.5
    min_requests: 3
    failure_window_seconds: 60
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
        weight: 1
      - id: normalized_b
        credential: OPENAI_API_KEY_B
        weight: 1
"""
    )
    manager = KeyPoolManager(clock=lambda: 0.0)
    for _ in range(5):
        manager.record_failure(pool, "a", retryable=False)
    count_a = 0
    count_b = 0
    for _ in range(400):
        selected = manager.select(pool, workspace_id=None, credential_available=_available)
        assert selected is not None
        if selected.id == "a":
            count_a += 1
        else:
            count_b += 1
    assert count_b > count_a * 5
    snap = manager.snapshot([pool])[0]
    entries = {item["id"]: item for item in snap["entries"]}
    assert entries["a"]["failure_rate"] == 1.0
    assert entries["normalized_b"]["failure_rate"] == 0.0


def test_affinity_keeps_entry_while_healthy_and_unbinds_on_failure() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: rotate
    affinity_ttl_seconds: 30
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
      - id: b
        credential: OPENAI_API_KEY_B
"""
    )
    now = [100.0]
    manager = KeyPoolManager(clock=lambda: now[0])

    first = manager.select(pool, workspace_id=None, credential_available=_available)
    assert first is not None and first.id == "a"
    manager.record_success(pool, "a", affinity_key="sess-1")

    # Round-robin cursor now points at b, but affinity keeps the session on a.
    bound = manager.select(
        pool, workspace_id=None, credential_available=_available, affinity_key="sess-1"
    )
    assert bound is not None and bound.id == "a"

    # A different workspace cannot reuse the binding.
    other_workspace = manager.select(
        pool,
        workspace_id="ws-other",
        credential_available=_available,
        affinity_key="sess-1",
    )
    assert other_workspace is not None and other_workspace.id == "b"

    # Advance the round-robin cursor back to b, then fail entry a.
    explicit = manager.select(pool, workspace_id=None, credential_available=_available)
    assert explicit is not None and explicit.id == "a"
    manager.record_failure(pool, "a", retryable=False, affinity_key="sess-1", workspace_id=None)
    # Binding cleared; selection resumes from the round-robin cursor at b.
    after_failure = manager.select(
        pool, workspace_id=None, credential_available=_available, affinity_key="sess-1"
    )
    assert after_failure is not None and after_failure.id == "b"


def test_affinity_expires_and_clears_when_entry_unavailable() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: rotate
    affinity_ttl_seconds: 10
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
      - id: b
        credential: OPENAI_API_KEY_B
"""
    )
    now = [0.0]
    manager = KeyPoolManager(clock=lambda: now[0])
    selected = manager.select(pool, workspace_id=None, credential_available=_available)
    assert selected is not None and selected.id == "a"
    manager.record_success(pool, "a", affinity_key="s", workspace_id=None)
    now[0] = 5.0
    bound = manager.select(
        pool, workspace_id=None, credential_available=_available, affinity_key="s"
    )
    assert bound is not None and bound.id == "a"
    now[0] = 11.0
    # Expired binding is ignored; cursor still points to b.
    expired = manager.select(
        pool, workspace_id=None, credential_available=_available, affinity_key="s"
    )
    assert expired is not None and expired.id == "b"

    manager.record_success(pool, "b", affinity_key="s2", workspace_id=None)
    only_a = manager.select(
        pool,
        workspace_id=None,
        credential_available=lambda name: name == "OPENAI_API_KEY_A",
        affinity_key="s2",
    )
    assert only_a is not None and only_a.id == "a"


def test_snapshot_health_fields_are_secret_free() -> None:
    pool = _pool(
        """
key_pools:
  - provider: openai
    strategy: weighted
    entries:
      - id: key-1
        credential: OPENAI_API_KEY_SECRET
        weight: 2
"""
    )
    manager = KeyPoolManager(clock=lambda: 0.0)
    manager.record_failure(pool, "key-1", retryable=True)
    snapshot = manager.snapshot([pool])
    assert snapshot[0]["strategy"] == "weighted"
    assert snapshot[0]["entries"][0]["weight"] == 2
    assert "failure_rate" in snapshot[0]["entries"][0]
    assert "OPENAI_API_KEY_SECRET" in str(snapshot)  # credential name, never secret value
    assert "cooling_down" in snapshot[0]["entries"][0]


def test_invalid_weight_rejected_in_config() -> None:
    from opengateway.credentials.pools import KeyPoolConfigurationError

    with pytest.raises(KeyPoolConfigurationError):
        parse_key_pools_text(
            """
key_pools:
  - provider: openai
    strategy: weighted
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
        weight: -2
"""
        )
