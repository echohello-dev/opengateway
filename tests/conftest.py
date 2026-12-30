"""Suite-wide test hermeticity.

``Settings`` loads ``.env`` from the CWD and reads the process
environment. Left alone, a developer's local ``.env`` (or exported
vars) silently leaks into tests and changes gateway behaviour — the
same class of bug as issue #46. This fixture points the CWD at a
per-test tmp dir and strips gateway env vars so every test starts
from documented defaults and sets exactly what it needs via
``monkeypatch.setenv`` (process env takes precedence over ``.env``
in pydantic-settings).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from opengateway.config import get_settings
from opengateway.credentials.pools import reset_pool_manager
from opengateway.credentials.workload import reset_workload_cache

_GATEWAY_ENV_VARS = (
    "ROOT_KEY",
    "REQUIRE_AUTH",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "ROUTES_JSON",
    "MODELS_JSON",
    "CATALOGUE_JSON",
    "PROVIDERS_JSON",
    "STRATEGIES_JSON",
    "ROUTERS_JSON",
    "BENCHMARKS_JSON",
    "MAX_NATIVE_ATTEMPTS",
    "ROUTING_COST_CONSTRAINT",
    "WORKSPACE_PAUSED",
    "DATABASE_URL",
    "REDIS_URL",
    "ENABLE_METRICS",
    "CREDENTIAL_STORE_PATH",
    "CREDENTIAL_KEK_FILE",
    "CREDENTIAL_KMS_KEY_ID",
    "CREDENTIAL_KMS_REGION",
    "PROVIDER_KEY_POOLS_FILE",
    "PROVIDER_KEY_POOLS_JSON",
    "WORKLOAD_IDENTITIES_JSON",
    "TRACE_ENABLED",
    "TRACE_CAPTURE_TEXT",
    "TRACE_STORE",
    "TRACE_DB_PATH",
    "TRACE_RETENTION_DAYS",
    "TRACE_RETENTION_BYTES",
    "TRACE_RETENTION_MAX_COUNT",
    "TRACE_SWEEP_INTERVAL_SECONDS",
)


@pytest.fixture(autouse=True)
def hermetic_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for var in _GATEWAY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    from opengateway.traces import reset_observability_state, reset_trace_store_cache

    reset_trace_store_cache()
    reset_observability_state()
    get_settings.cache_clear()
    reset_pool_manager()
    reset_workload_cache()
    yield
    reset_trace_store_cache()
    reset_observability_state()
    get_settings.cache_clear()
    reset_pool_manager()
    reset_workload_cache()
