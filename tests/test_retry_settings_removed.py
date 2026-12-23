"""MAX_RETRIES and RETRY_BACKOFF are no longer settings; stale values are ignored.

The only retry is one fallback attempt (see docs/configuration.md#provider-fallback). The
settings were never read, so the primary provider was never retried on a schedule.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from opengateway.config import Settings, get_settings


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("field", ["max_retries", "retry_backoff"])
def test_settings_has_no_retry_field(field: str) -> None:
    assert field not in Settings.model_fields


def test_stale_retry_env_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_RETRIES", "5")
    monkeypatch.setenv("RETRY_BACKOFF", "0.5")

    settings = get_settings()

    assert not hasattr(settings, "max_retries")
    assert not hasattr(settings, "retry_backoff")
