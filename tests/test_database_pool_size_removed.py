"""DATABASE_POOL_SIZE is no longer a setting; a stale value in the environment is ignored.

The bridge opens one connection per lookup (a pool cannot outlive its one-shot event
loop), so the setting was never read. See adr/003-mojo-default.md.
"""

from __future__ import annotations

import pytest

from opengateway.config import Settings, get_settings


def test_settings_has_no_database_pool_size_field() -> None:
    assert "database_pool_size" not in Settings.model_fields


def test_stale_database_pool_size_env_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", "25")
    get_settings.cache_clear()

    settings = get_settings()

    assert not hasattr(settings, "database_pool_size")
    assert settings.database_url is None
    get_settings.cache_clear()
