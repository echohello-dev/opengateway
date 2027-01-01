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

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from opengateway.audit import reset_audit_state, reset_audit_store_cache
from opengateway.config import get_settings
from opengateway.credentials.pools import reset_pool_manager
from opengateway.credentials.workload import reset_workload_cache
from opengateway.health import reset_health_tracker
from opengateway.hotpath import reset_hotpath_state
from opengateway.log_setup import configure_logging
from opengateway.otel import reset_otel_exporter

# Stable verifier pepper for the test process. Set at import time too so
# module-level test constants (``_hash_key(TENANT_KEY)``) agree with the
# per-test settings snapshot.
_TEST_VERIFIER_ROOT = "test-verifier-root-0123456789abcdef0123456789abcdef"
os.environ["VERIFIER_ROOT"] = _TEST_VERIFIER_ROOT

_GATEWAY_ENV_VARS = (
    "LOCAL_SERVERS",
    "ROOT_KEY",
    "VERIFIER_ROOT",
    "API_KEY_PEPPER",
    "VERIFIER_ROOT_PREVIOUS",
    "API_KEY_PEPPER_PREVIOUS",
    "FINGERPRINT_KEY",
    "KEY_HASH_LEGACY_UNTIL",
    "KEY_ROTATION_GRACE_SECONDS",
    "KEY_ROTATION_MAX_GRACE_SECONDS",
    "OG_ALLOW_INSECURE_DEV_DEFAULTS",
    "ALLOW_INSECURE_DEV_DEFAULTS",
    "REQUIRE_AUTH",
    "PUBLIC_URL",
    "RETENTION_SWEEP_INTERVAL_SECONDS",
    "TRACE_RECORDING_REFRESH_SECONDS",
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
    "RETRY_BACKOFF_BASE_SECONDS",
    "RETRY_BACKOFF_MAX_SECONDS",
    "RETRY_JITTER_FRACTION",
    "RETRY_TIME_BUDGET_SECONDS",
    "RETRY_SAME_TARGET_ATTEMPTS",
    "HEALTH_ENABLED",
    "HEALTH_FAILURE_RATE_THRESHOLD",
    "HEALTH_MIN_REQUESTS",
    "HEALTH_WINDOW_SECONDS",
    "HEALTH_CONSECUTIVE_FAILURE_THRESHOLD",
    "HEALTH_COOLDOWN_SECONDS",
    "HEALTH_MAX_COOLDOWN_SECONDS",
    "RATE_LIMIT_FAILURE_MODE",
    "RATE_LIMIT_FAILURE_POLICY",
    "ROUTING_COST_CONSTRAINT",
    "WORKSPACE_PAUSED",
    "HOSTED_PROVIDERS",
    "DATABASE_URL",
    "CONTROL_PLANE_STORE",
    "CONTROL_PLANE_DB_PATH",
    "REDIS_URL",
    "ENABLE_METRICS",
    "CREDENTIAL_STORE_PATH",
    "CREDENTIAL_KEK_FILE",
    "CREDENTIAL_KEK_FILE_PREVIOUS",
    "CREDENTIAL_KMS_KEY_ID",
    "CREDENTIAL_KMS_KEY_ID_PREVIOUS",
    "CREDENTIAL_KMS_REGION",
    "PROVIDER_KEY_POOLS_FILE",
    "PROVIDER_KEY_POOLS_JSON",
    "WORKLOAD_IDENTITIES_JSON",
    "SSO_ENABLED",
    "OIDC_ENABLED",
    "SSO_PRESET",
    "OIDC_PRESET",
    "SSO_DISPLAY_NAME",
    "SSO_ISSUER",
    "OIDC_ISSUER",
    "SSO_CLIENT_ID",
    "OIDC_CLIENT_ID",
    "SSO_CLIENT_SECRET",
    "OIDC_CLIENT_SECRET",
    "SSO_REDIRECT_URI",
    "OIDC_REDIRECT_URI",
    "SSO_POST_LOGIN_REDIRECT",
    "OIDC_POST_LOGIN_REDIRECT",
    "SSO_SCOPES",
    "OIDC_SCOPES",
    "SSO_GROUPS_CLAIM",
    "OIDC_GROUPS_CLAIM",
    "SSO_GROUP_ROLE_MAP_JSON",
    "OIDC_GROUP_ROLE_MAP_JSON",
    "SSO_ALLOWED_EMAIL_DOMAINS",
    "OIDC_ALLOWED_EMAIL_DOMAINS",
    "SSO_DEFAULT_ORG_ROLE",
    "OIDC_DEFAULT_ORG_ROLE",
    "SSO_REQUIRE_SSO",
    "OIDC_REQUIRE_SSO",
    "REQUIRE_SSO",
    "SSO_ACCOUNT_LINKING",
    "OIDC_ACCOUNT_LINKING",
    "SSO_AUTO_PROVISION",
    "OIDC_AUTO_PROVISION",
    "SSO_SESSION_TTL_HOURS",
    "OIDC_SESSION_TTL_HOURS",
    "SSO_AUTHORIZATION_ENDPOINT",
    "OIDC_AUTHORIZATION_ENDPOINT",
    "SSO_TOKEN_ENDPOINT",
    "OIDC_TOKEN_ENDPOINT",
    "SSO_JWKS_URI",
    "OIDC_JWKS_URI",
    "SSO_USERINFO_ENDPOINT",
    "OIDC_USERINFO_ENDPOINT",
    "SSO_HTTP_TIMEOUT",
    "OIDC_HTTP_TIMEOUT",
    "SSO_STATE_TTL_SECONDS",
    "OIDC_STATE_TTL_SECONDS",
    "SCIM_ENABLED",
    "SCIM_TOKEN_PREFIX",
    "TRACE_ENABLED",
    "TRACE_CAPTURE_TEXT",
    "TRACE_STORE",
    "TRACE_DB_PATH",
    "TRACE_RETENTION_DAYS",
    "TRACE_RETENTION_BYTES",
    "TRACE_RETENTION_MAX_COUNT",
    "TRACE_SWEEP_INTERVAL_SECONDS",
    "BUDGET_STORE",
    "BUDGET_DB_PATH",
    "BUDGET_KEY_CONCURRENCY",
    "BUDGET_SCOPE_CONCURRENCY",
    "BUDGET_RESERVATION_TTL_SECONDS",
    "BUDGET_SPOOL_PATH",
    "MAX_REQUEST_OUTPUT_TOKENS",
    "ALERT_THRESHOLDS",
    "BUDGET_ALERT_THRESHOLDS",
    "ALERT_EVAL_INTERVAL_SECONDS",
    "ALERT_RETENTION_DAYS",
    "ALERT_READ_AFTER_DAYS",
    "ALERT_DELIVERY_MAX_ATTEMPTS",
    "ALERT_DELIVERY_WINDOW_HOURS",
    "ALERT_DELIVERY_BACKOFF_SECONDS",
    "ALERT_MAX_CONNECTIONS",
    "ALERT_TEST_SEND_COOLDOWN_SECONDS",
    "ALERT_WEBHOOK_ALLOWED_HOSTS",
    "ALERT_ALLOW_PRIVATE_WEBHOOKS",
    "OG_ALERT_ALLOW_PRIVATE_WEBHOOKS",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "SMTP_USE_TLS",
    "SMTP_SSL",
    "SMTP_IMPLICIT_TLS",
    "SMTP_FROM",
    "ALERT_EMAIL_TO",
    "SLACK_WEBHOOK_URL",
    "SLACK_BOT_TOKEN",
    "SLACK_CHANNEL",
    "RESPONSE_STORE_TTL_SECONDS",
    "RESPONSES_STORE_TTL_SECONDS",
    "RESPONSE_TTL_SECONDS",
    "RESPONSE_STORE_PATH",
    "RESPONSES_STORE_PATH",
    "RESPONSE_STORE",
    "GEMINI_FILES_MAX_FILE_BYTES",
    "GEMINI_FILES_MAX_FILE_SIZE",
    "GEMINI_FILES_MAX_UPLOAD_BYTES",
    "GEMINI_FILE_MAX_BYTES",
    "GEMINI_FILES_MAX_BYTES",
    "GEMINI_FILES_MAX_TOTAL_BYTES",
    "GEMINI_FILES_TOTAL_BYTES",
    "GEMINI_FILES_MAX_COUNT",
    "GEMINI_FILE_MAX_COUNT",
    "TRACE_INGEST_TOKEN",
    "OBSERVABILITY_INGEST_TOKEN",
    "OTEL_INGEST_TOKEN",
    "TRACE_INGEST_API_KEY",
    "OG_INGEST_TOKEN",
    "OTEL_SERVICE_NAME",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_TIMEOUT",
    "OTEL_EXPORTER_OTLP_TIMEOUT_SECONDS",
    "OTEL_EXPORT_TIMEOUT_SECONDS",
    "OTEL_EXPORT_TIMEOUT",
    "OTEL_MAX_INFLIGHT",
    "OTEL_EXPORT_MAX_INFLIGHT",
    "OTEL_EXPORT_MAX_IN_FLIGHT",
    "OTEL_DRAINS",
    "OTEL_SDK_DISABLED",
    "AUDIT_ENABLED",
    "AUDIT_STORE",
    "AUDIT_DB_PATH",
    "AUDIT_RETENTION_DAYS",
    "AUDIT_MAX_AGE_DAYS",
    "AUDIT_RETENTION_MAX_EVENTS",
    "AUDIT_MAX_EVENTS",
    "AUDIT_RETENTION_EVENTS",
    "AUDIT_RETENTION_MAX_COUNT",
    "AUDIT_SWEEP_INTERVAL_SECONDS",
    "BRAINTRUST_API_KEY",
    "BRAINTRUST_API_TOKEN",
    "BRAINTRUST_OTEL_ENDPOINT",
    "BRAINTRUST_API_URL",
    "ARIZE_API_KEY",
    "ARIZE_PHOENIX_API_KEY",
    "PHOENIX_API_KEY",
    "ARIZE_SPACE_ID",
    "ARIZE_PROJECT_NAME",
    "ARIZE_PROJECT",
    "PHOENIX_SPACE_ID",
    "ARIZE_OTEL_ENDPOINT",
    "ARIZE_PHOENIX_ENDPOINT",
    "PHOENIX_COLLECTOR_ENDPOINT",
    "SIGNOZ_OTEL_ENDPOINT",
    "SIGNOZ_INGESTION_ENDPOINT",
    "SIGNOZ_ENDPOINT",
    "SIGNOZ_URL",
    "SIGNOZ_INGESTION_KEY",
    "SIGNOZ_API_KEY",
    "SIGNOZ_ACCESS_TOKEN",
    "LANGSMITH_API_KEY",
    "LANGCHAIN_API_KEY",
    "LANGSMITH_OTEL_ENDPOINT",
    "LANGCHAIN_OTEL_ENDPOINT",
    "LANGSMITH_ENDPOINT",
    "LANGCHAIN_ENDPOINT",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
    "LANGFUSE_BASEURL",
    "LANGFUSE_OTEL_ENDPOINT",
    "WANDB_API_KEY",
    "WEAVE_API_KEY",
    "WEAVE_OTEL_ENDPOINT",
    "WANDB_OTEL_ENDPOINT",
    "GALILEO_API_KEY",
    "GALILEO_PROJECT_ID",
    "GALILEO_PROJECT",
    "GALILEO_LOG_STREAM_ID",
    "GALILEO_LOG_STREAM",
    "GALILEO_OTEL_ENDPOINT",
    "DD_API_KEY",
    "DATADOG_API_KEY",
    "DD_SITE",
    "DATADOG_SITE",
    "DD_OTEL_ENDPOINT",
    "DATADOG_OTEL_ENDPOINT",
    "HONEYCOMB_API_KEY",
    "HONEYCOMB_DATASET",
    "HONEYCOMB_OTEL_ENDPOINT",
    "NEW_RELIC_LICENSE_KEY",
    "NEW_RELIC_API_KEY",
    "NR_LICENSE_KEY",
    "NEW_RELIC_ACCOUNT_ID",
    "NEW_RELIC_OTEL_ENDPOINT",
    "NEWRELIC_OTEL_ENDPOINT",
    "MAX_REQUEST_BODY_BYTES",
    "MAX_DECOMPRESSED_BODY_BYTES",
    "MAX_JSON_DECOMPRESSED_BYTES",
    "MAX_COMPRESSION_RATIO",
    "MAX_DECOMPRESS_RATIO",
    "MAX_CONTENT_ENCODING_LAYERS",
    "JSON_CONTENT_TYPES",
    "OUTBOUND_ALLOWED_HOSTS",
    "OUTBOUND_ALLOW_PRIVATE_NETWORKS",
    "OG_OUTBOUND_ALLOW_PRIVATE",
    "GUARDRAILS_JSON",
    "GUARDRAIL_EXECUTION",
    "LOG_LEVEL",
)


@pytest.fixture(autouse=True)
def hermetic_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for var in _GATEWAY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    os.environ["VERIFIER_ROOT"] = _TEST_VERIFIER_ROOT
    from opengateway.alerts import reset_delivery_state
    from opengateway.budgets import reset_concurrency_state, reset_store_cache
    from opengateway.control_plane.service import reset_device_rate_limits
    from opengateway.response_store import reset_response_store_cache
    from opengateway.traces import reset_observability_state, reset_trace_store_cache

    reset_trace_store_cache()
    reset_observability_state()
    reset_store_cache()
    reset_concurrency_state()
    reset_delivery_state()
    reset_device_rate_limits()
    reset_response_store_cache()
    reset_audit_store_cache()
    reset_audit_state()
    reset_otel_exporter()
    from opengateway.guardrails import reset_guardrail_state

    reset_guardrail_state()

    get_settings.cache_clear()
    reset_hotpath_state()
    reset_pool_manager()
    reset_health_tracker()
    reset_workload_cache()
    # Pass the level in. Calling configure_logging() with no argument
    # would cache Settings before the test sets env vars.
    configure_logging("INFO")
    yield
    reset_otel_exporter()
    reset_health_tracker()
    reset_hotpath_state()
    reset_trace_store_cache()
    reset_observability_state()
    reset_store_cache()
    reset_concurrency_state()
    reset_delivery_state()
    reset_response_store_cache()
    reset_audit_store_cache()
    reset_audit_state()
    reset_guardrail_state()

    get_settings.cache_clear()
    reset_hotpath_state()
    reset_pool_manager()
    reset_health_tracker()
    reset_workload_cache()
