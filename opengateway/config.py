from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import (
    AliasChoices,
    AnyHttpUrl,
    BaseModel,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from opengateway.credentials.models import (
    KeyPool,
    WorkloadIdentityPrincipal,
    validate_workload_identities,
)

LocalName = Literal["lmstudio", "vllm", "llamacpp", "localai", "sglang"]


class LocalServer(BaseModel, extra="forbid"):
    base_url: HttpUrl
    api_key: SecretStr | None = None
    models: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def check_endpoint(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("Use a base URL without credentials, query or fragment")
        if not (url.path or "").rstrip("/").endswith("/v1"):
            raise ValueError("Include /v1 in the local server base URL")
        return url


class RouteRule(BaseSettings):
    """One per-model routing rule.

    Each rule pins a primary provider and (optionally) a fallback
    provider that the bridge retries on retryable failures. Pricing
    fields drive the per-virtual-key dollar cost cap (``max_cost_usd``).

    Sourced from the ``ROUTES_JSON`` environment variable as a JSON
    array. Empty list ⇒ prefix-based fallback (``gpt-*`` → OpenAI,
    ``claude-*`` → Anthropic, etc.) is used, preserving pre-#4
    behaviour.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    model: str
    primary: str
    fallback: str | None = None
    input_price_per_1k: float = 0.0
    output_price_per_1k: float = 0.0
    max_output_tokens: int | None = None
    # Optional capability overrides for the model route. Keys match
    # ``opengateway.capabilities.ModelCapabilities`` fields, e.g.
    # ``{"tools": false, "structured_output": true}``.
    capabilities: dict[str, Any] = Field(default_factory=dict)


DEFAULT_OUTPUT_TOKENS = 4096


def output_token_limit(rule: RouteRule | None, *requested: object) -> object:
    """The output limit for a request: the first of ``requested`` that was
    sent, else the route's ``max_output_tokens``, else the gateway default.

    Admission checks and adapters that must send a limit both use this, so
    the reservation covers what the provider is asked for.
    """
    route_limit = rule.max_output_tokens if rule is not None else None
    for value in (*requested, route_limit):
        if value is not None:
            return value
    return DEFAULT_OUTPUT_TOKENS


class HostedProvider(BaseModel):
    api_key: SecretStr
    base_url: AnyHttpUrl | None = None

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url and (
            url.scheme != "https" or url.username or url.password or url.query or url.fragment
        ):
            raise ValueError("Expected an HTTPS base URL without credentials, query or fragment")
        return url


class Settings(BaseSettings):
    """Gateway configuration. All values can be overridden via environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    local_servers: dict[LocalName, LocalServer] = Field(default_factory=dict)

    # App
    app_name: str = Field(default="opengateway")
    app_version: str = Field(default="0.1.0")
    debug: bool = Field(default=False)

    # Server
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8080)
    workers: int = Field(default=1)
    public_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("PUBLIC_URL", "public_url"),
    )

    # Auth
    root_key: str = Field(default="sk-root-change-me")
    require_auth: bool = Field(default=True)
    # Versioned HMAC-SHA256 verifier pepper for API keys, admin keys, SCIM
    # tokens and sessions. Falls back to ROOT_KEY when unset; set a dedicated
    # value in production (see ADR-012 secret key set).
    verifier_root: str | None = Field(
        default=None,
        validation_alias=AliasChoices("VERIFIER_ROOT", "API_KEY_PEPPER", "verifier_root"),
    )
    verifier_root_previous: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "VERIFIER_ROOT_PREVIOUS", "API_KEY_PEPPER_PREVIOUS", "verifier_root_previous"
        ),
    )
    fingerprint_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("FINGERPRINT_KEY", "fingerprint_key"),
    )
    # Optional ISO-8601 deadline after which legacy truncated SHA-256 hashes
    # are no longer accepted (unset keeps the upgrade window open).
    key_hash_legacy_until: str | None = Field(
        default=None,
        validation_alias=AliasChoices("KEY_HASH_LEGACY_UNTIL", "key_hash_legacy_until"),
    )
    # Rotation overlap: the previous secret remains valid for this many
    # seconds after rotation, bounded by key_rotation_max_grace_seconds.
    key_rotation_grace_seconds: int = Field(
        default=86400,
        ge=0,
        validation_alias=AliasChoices("KEY_ROTATION_GRACE_SECONDS", "key_rotation_grace_seconds"),
    )
    key_rotation_max_grace_seconds: int = Field(
        default=7 * 86400,
        ge=0,
        validation_alias=AliasChoices(
            "KEY_ROTATION_MAX_GRACE_SECONDS", "key_rotation_max_grace_seconds"
        ),
    )
    # Local-development escape hatch: allow the known default/weak ROOT_KEY
    # at startup. Never enable this on a reachable deployment.
    allow_insecure_dev_defaults: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "OG_ALLOW_INSECURE_DEV_DEFAULTS",
            "ALLOW_INSECURE_DEV_DEFAULTS",
            "allow_insecure_dev_defaults",
        ),
    )

    # Database (unset = root-key-only auth, no persistence)
    database_url: str | None = Field(default=None)
    # Control-plane state (ADR-009 / #138): auto uses Postgres when
    # DATABASE_URL is set, otherwise embedded SQLite.
    control_plane_store: str = Field(default="auto")
    control_plane_db_path: str = Field(default=".opengateway/control-plane.sqlite3")

    # Redis (unset = no distributed rate limiting)
    redis_url: str | None = Field(default=None)

    # Providers
    hosted_providers: dict[str, HostedProvider] = Field(default_factory=dict)
    openai_api_key: str | None = Field(default=None)
    anthropic_api_key: str | None = Field(default=None)
    openai_base_url: str | None = Field(default=None)
    anthropic_base_url: str | None = Field(default=None)
    default_timeout: int = Field(default=60)
    # Bounded retry policy (P1 reliability). Same-target retries are applied
    # only when no untried provider target remains (or for continuation
    # requests) so provider fallback is not amplified by duplicate attempts.
    retry_backoff_base_seconds: float = Field(
        default=0.25,
        ge=0.0,
        validation_alias=AliasChoices("RETRY_BACKOFF_BASE_SECONDS", "retry_backoff_base_seconds"),
    )
    retry_backoff_max_seconds: float = Field(
        default=8.0,
        ge=0.0,
        validation_alias=AliasChoices("RETRY_BACKOFF_MAX_SECONDS", "retry_backoff_max_seconds"),
    )
    retry_jitter_fraction: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        validation_alias=AliasChoices("RETRY_JITTER_FRACTION", "retry_jitter_fraction"),
    )
    retry_time_budget_seconds: float = Field(
        default=30.0,
        ge=0.0,
        validation_alias=AliasChoices("RETRY_TIME_BUDGET_SECONDS", "retry_time_budget_seconds"),
    )
    retry_same_target_attempts: int = Field(
        default=1,
        ge=0,
        le=8,
        validation_alias=AliasChoices("RETRY_SAME_TARGET_ATTEMPTS", "retry_same_target_attempts"),
    )
    # Shared provider/deployment health and circuit breaker.
    health_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("HEALTH_ENABLED", "health_enabled"),
    )
    health_failure_rate_threshold: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        validation_alias=AliasChoices(
            "HEALTH_FAILURE_RATE_THRESHOLD", "health_failure_rate_threshold"
        ),
    )
    health_min_requests: int = Field(
        default=5,
        ge=1,
        validation_alias=AliasChoices("HEALTH_MIN_REQUESTS", "health_min_requests"),
    )
    health_window_seconds: float = Field(
        default=60.0,
        ge=1.0,
        validation_alias=AliasChoices("HEALTH_WINDOW_SECONDS", "health_window_seconds"),
    )
    health_consecutive_failure_threshold: int = Field(
        default=5,
        ge=1,
        validation_alias=AliasChoices(
            "HEALTH_CONSECUTIVE_FAILURE_THRESHOLD",
            "health_consecutive_failure_threshold",
        ),
    )
    health_cooldown_seconds: float = Field(
        default=30.0,
        ge=0.0,
        validation_alias=AliasChoices("HEALTH_COOLDOWN_SECONDS", "health_cooldown_seconds"),
    )
    health_max_cooldown_seconds: float = Field(
        default=300.0,
        ge=0.0,
        validation_alias=AliasChoices("HEALTH_MAX_COOLDOWN_SECONDS", "health_max_cooldown_seconds"),
    )
    # Redis rate-limiter failure policy for configured quota enforcement.
    rate_limit_failure_mode: str = Field(
        default="fail-open",
        validation_alias=AliasChoices(
            "RATE_LIMIT_FAILURE_MODE",
            "RATE_LIMIT_FAILURE_POLICY",
            "rate_limit_failure_mode",
        ),
    )

    @field_validator("rate_limit_failure_mode")
    @classmethod
    def _validate_rate_limit_failure_mode(cls, value: str) -> str:
        cleaned = str(value).strip().lower().replace("_", "-")
        if cleaned in {"fail-open", "open"}:
            return "fail-open"
        if cleaned in {"fail-closed", "closed"}:
            return "fail-closed"
        raise ValueError("rate_limit_failure_mode must be 'fail-open' or 'fail-closed'")

    # Routes (empty list = prefix-based fallback; see RouteRule docstring).
    # Aliases ``ROUTES_JSON`` for the env var name, falls back to the
    # field name ``routes`` so tests can also construct ``Settings``
    # directly with ``routes=[...]``.
    routes: list[RouteRule] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ROUTES_JSON", "routes"),
    )

    # Model catalogue (ADR-006). ``MODELS_JSON`` describes logical models,
    # per-dialect provider routes, availability flags, custom routes and
    # aliases. ``PROVIDERS_JSON`` overrides provider metadata such as
    # enabled state, first-party status and retirement dates. Both are
    # optional: when unset the catalogue is bootstrapped from ``ROUTES_JSON``
    # and the legacy prefix table.
    models: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("MODELS_JSON", "CATALOGUE_JSON", "models"),
    )
    providers: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("PROVIDERS_JSON", "providers"),
    )

    # Declarative routing strategies and synthetic router model IDs (ADR-007 /
    # issue #134). Routers may also be declared as ``type: "router"`` entries
    # in MODELS_JSON. ``BENCHMARKS_JSON`` supplies benchmark-backed facts
    # (intelligence, time-per-task and optional overrides) keyed by model,
    # provider, dialect and optional reasoning effort.
    strategies: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("STRATEGIES_JSON", "strategies"),
    )
    routers: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ROUTERS_JSON", "routers"),
    )
    benchmarks: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("BENCHMARKS_JSON", "benchmarks"),
    )
    max_native_attempts: int = Field(
        default=8,
        ge=1,
        le=16,
        validation_alias=AliasChoices("MAX_NATIVE_ATTEMPTS", "max_native_attempts"),
    )
    routing_cost_constraint: float = Field(
        default=0.01,
        validation_alias=AliasChoices(
            "ROUTING_COST_CONSTRAINT",
            "routing_cost_constraint",
        ),
    )

    # Workspace-level pause (ADR-006 availability state ``workspace_paused``).
    # Full workspace management lands in #138; this flag lets deployments and
    # tests exercise the state now.
    workspace_paused: bool = Field(
        default=False,
        validation_alias=AliasChoices("WORKSPACE_PAUSED", "workspace_paused"),
    )

    # Provider credential store (ADR-012 / issue #137)
    credential_store_path: str = Field(default="provider-credentials.json")
    credential_kek_file: str | None = Field(default=None)
    credential_kek_file_previous: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "CREDENTIAL_KEK_FILE_PREVIOUS", "credential_kek_file_previous"
        ),
    )
    credential_kms_key_id_previous: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "CREDENTIAL_KMS_KEY_ID_PREVIOUS", "credential_kms_key_id_previous"
        ),
    )
    credential_kms_key_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "CREDENTIAL_KMS_KEY_ID",
            "CREDENTIAL_KEK_KMS_KEY_ID",
            "credential_kms_key_id",
        ),
    )
    credential_kms_region: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "CREDENTIAL_KMS_REGION",
            "CREDENTIAL_KEK_REGION",
            "AWS_REGION",
            "credential_kms_region",
        ),
    )
    provider_key_pools_file: str | None = Field(default=None)
    provider_key_pools: list[KeyPool] = Field(
        default_factory=list,
        validation_alias=AliasChoices("PROVIDER_KEY_POOLS_JSON", "provider_key_pools"),
    )
    workload_identities: list[WorkloadIdentityPrincipal] = Field(
        default_factory=list,
        validation_alias=AliasChoices("WORKLOAD_IDENTITIES_JSON", "workload_identities"),
    )

    # OIDC SSO for the dashboard (ADR-009 / issue #140).
    # ``SSO_ENABLED`` defaults to true so configuring an issuer and client id
    # is enough to enable the flow; set false for an explicit kill switch.
    sso_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("SSO_ENABLED", "OIDC_ENABLED", "sso_enabled"),
    )
    sso_preset: str = Field(
        default="generic",
        validation_alias=AliasChoices("SSO_PRESET", "OIDC_PRESET", "sso_preset"),
    )
    sso_display_name: str = Field(
        default="OpenID Connect",
        validation_alias=AliasChoices("SSO_DISPLAY_NAME", "sso_display_name"),
    )
    sso_issuer: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SSO_ISSUER", "OIDC_ISSUER", "sso_issuer"),
    )
    sso_client_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SSO_CLIENT_ID", "OIDC_CLIENT_ID", "sso_client_id"),
    )
    sso_client_secret: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SSO_CLIENT_SECRET", "OIDC_CLIENT_SECRET", "sso_client_secret"
        ),
    )
    sso_redirect_uri: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SSO_REDIRECT_URI", "OIDC_REDIRECT_URI", "sso_redirect_uri"),
    )
    sso_post_login_redirect: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SSO_POST_LOGIN_REDIRECT", "OIDC_POST_LOGIN_REDIRECT", "sso_post_login_redirect"
        ),
    )
    sso_scopes: str = Field(
        default="openid profile email",
        validation_alias=AliasChoices("SSO_SCOPES", "OIDC_SCOPES", "sso_scopes"),
    )
    sso_groups_claim: str = Field(
        default="groups",
        validation_alias=AliasChoices("SSO_GROUPS_CLAIM", "OIDC_GROUPS_CLAIM", "sso_groups_claim"),
    )
    sso_group_role_map: Annotated[dict[str, object], NoDecode] = Field(
        default_factory=dict,
        validation_alias=AliasChoices(
            "SSO_GROUP_ROLE_MAP_JSON", "OIDC_GROUP_ROLE_MAP_JSON", "sso_group_role_map"
        ),
    )
    sso_allowed_email_domains: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "SSO_ALLOWED_EMAIL_DOMAINS",
            "OIDC_ALLOWED_EMAIL_DOMAINS",
            "sso_allowed_email_domains",
        ),
    )
    sso_default_org_role: str | None = Field(
        default="member",
        validation_alias=AliasChoices(
            "SSO_DEFAULT_ORG_ROLE", "OIDC_DEFAULT_ORG_ROLE", "sso_default_org_role"
        ),
    )
    sso_require_sso: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "SSO_REQUIRE_SSO", "OIDC_REQUIRE_SSO", "REQUIRE_SSO", "sso_require_sso"
        ),
    )
    sso_account_linking: str = Field(
        default="verified_email",
        validation_alias=AliasChoices(
            "SSO_ACCOUNT_LINKING", "OIDC_ACCOUNT_LINKING", "sso_account_linking"
        ),
    )
    sso_auto_provision: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "SSO_AUTO_PROVISION", "OIDC_AUTO_PROVISION", "sso_auto_provision"
        ),
    )
    sso_session_ttl_hours: int = Field(
        default=12,
        validation_alias=AliasChoices(
            "SSO_SESSION_TTL_HOURS", "OIDC_SESSION_TTL_HOURS", "sso_session_ttl_hours"
        ),
    )
    sso_authorization_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SSO_AUTHORIZATION_ENDPOINT",
            "OIDC_AUTHORIZATION_ENDPOINT",
            "sso_authorization_endpoint",
        ),
    )
    sso_token_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SSO_TOKEN_ENDPOINT", "OIDC_TOKEN_ENDPOINT", "sso_token_endpoint"
        ),
    )
    sso_jwks_uri: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SSO_JWKS_URI", "OIDC_JWKS_URI", "sso_jwks_uri"),
    )
    sso_userinfo_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SSO_USERINFO_ENDPOINT", "OIDC_USERINFO_ENDPOINT", "sso_userinfo_endpoint"
        ),
    )
    sso_http_timeout: float = Field(
        default=10.0,
        validation_alias=AliasChoices("SSO_HTTP_TIMEOUT", "OIDC_HTTP_TIMEOUT", "sso_http_timeout"),
    )
    sso_state_ttl_seconds: int = Field(
        default=600,
        validation_alias=AliasChoices(
            "SSO_STATE_TTL_SECONDS", "OIDC_STATE_TTL_SECONDS", "sso_state_ttl_seconds"
        ),
    )

    # SCIM 2.0 provisioning (ADR-009 / issue #140).
    scim_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("SCIM_ENABLED", "scim_enabled"),
    )
    scim_token_prefix: str = Field(
        default="scim_",
        validation_alias=AliasChoices("SCIM_TOKEN_PREFIX", "scim_token_prefix"),
    )

    # Budgets, limits and alerts (ADR-008, issues #135/#136).
    # Storage follows the trace-store convention: embedded SQLite when
    # DATABASE_URL is unset, shared Postgres when it is set (or forced).
    budget_store: str = Field(
        default="auto",
        validation_alias=AliasChoices("BUDGET_STORE", "budget_store"),
    )
    budget_db_path: str = Field(
        default=".opengateway/budgets.sqlite3",
        validation_alias=AliasChoices("BUDGET_DB_PATH", "budget_db_path"),
    )
    budget_key_concurrency: int = Field(
        default=32,
        validation_alias=AliasChoices("BUDGET_KEY_CONCURRENCY", "budget_key_concurrency"),
    )
    budget_scope_concurrency: int = Field(
        default=256,
        validation_alias=AliasChoices("BUDGET_SCOPE_CONCURRENCY", "budget_scope_concurrency"),
    )
    budget_reservation_ttl_seconds: float = Field(
        default=900.0,
        validation_alias=AliasChoices(
            "BUDGET_RESERVATION_TTL_SECONDS", "budget_reservation_ttl_seconds"
        ),
    )
    budget_spool_path: str = Field(
        default=".opengateway/spend-spool.jsonl",
        validation_alias=AliasChoices("BUDGET_SPOOL_PATH", "budget_spool_path"),
    )
    max_request_output_tokens: int = Field(
        default=65536,
        validation_alias=AliasChoices("MAX_REQUEST_OUTPUT_TOKENS", "max_request_output_tokens"),
    )
    alert_thresholds: list[float] = Field(
        default_factory=lambda: [50.0, 80.0, 100.0],
        validation_alias=AliasChoices(
            "ALERT_THRESHOLDS", "BUDGET_ALERT_THRESHOLDS", "alert_thresholds"
        ),
    )
    alert_eval_interval_seconds: float = Field(
        default=15.0,
        validation_alias=AliasChoices("ALERT_EVAL_INTERVAL_SECONDS", "alert_eval_interval_seconds"),
    )
    alert_retention_days: float = Field(
        default=180.0,
        validation_alias=AliasChoices("ALERT_RETENTION_DAYS", "alert_retention_days"),
    )
    alert_read_after_days: float = Field(
        default=30.0,
        validation_alias=AliasChoices("ALERT_READ_AFTER_DAYS", "alert_read_after_days"),
    )
    alert_delivery_max_attempts: int = Field(
        default=10,
        validation_alias=AliasChoices("ALERT_DELIVERY_MAX_ATTEMPTS", "alert_delivery_max_attempts"),
    )
    alert_delivery_window_hours: float = Field(
        default=24.0,
        validation_alias=AliasChoices("ALERT_DELIVERY_WINDOW_HOURS", "alert_delivery_window_hours"),
    )
    alert_delivery_backoff_seconds: float = Field(
        default=1.0,
        validation_alias=AliasChoices(
            "ALERT_DELIVERY_BACKOFF_SECONDS", "alert_delivery_backoff_seconds"
        ),
    )
    alert_max_connections: int = Field(
        default=4,
        validation_alias=AliasChoices("ALERT_MAX_CONNECTIONS", "alert_max_connections"),
    )
    alert_test_send_cooldown_seconds: float = Field(
        default=30.0,
        validation_alias=AliasChoices(
            "ALERT_TEST_SEND_COOLDOWN_SECONDS", "alert_test_send_cooldown_seconds"
        ),
    )
    # SMTP transport configuration (recipients come from channels or ALERT_EMAIL_TO).
    smtp_host: str | None = Field(default=None)
    smtp_port: int = Field(default=587)
    smtp_username: str | None = Field(default=None)
    smtp_password: str | None = Field(default=None)
    smtp_use_tls: bool = Field(
        default=True,
        validation_alias=AliasChoices("SMTP_USE_TLS", "SMTP_TLS", "smtp_use_tls"),
    )
    smtp_ssl: bool = Field(
        default=False,
        validation_alias=AliasChoices("SMTP_SSL", "SMTP_IMPLICIT_TLS", "smtp_ssl"),
    )
    smtp_from: str = Field(default="opengateway@localhost")
    alert_email_to: str | None = Field(default=None)
    # Slack incoming webhook and optional Slack app token.
    slack_webhook_url: str | None = Field(default=None)
    # Outbound alert webhook destination policy. Slack webhooks must target
    # hooks.slack.com or a host explicitly listed here; private, loopback,
    # link-local and metadata targets are refused by default.
    alert_webhook_allowed_hosts: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ALERT_WEBHOOK_ALLOWED_HOSTS", "alert_webhook_allowed_hosts"),
    )
    alert_allow_private_webhooks: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "ALERT_ALLOW_PRIVATE_WEBHOOKS",
            "OG_ALERT_ALLOW_PRIVATE_WEBHOOKS",
            "alert_allow_private_webhooks",
        ),
    )
    slack_bot_token: str | None = Field(default=None)
    slack_channel: str | None = Field(default=None)

    # Central outbound destination policy (SSRF guard) used by OIDC, OTLP
    # export, provider base URLs, alert webhooks and other operator-configured
    # URLs. Private/loopback/link-local/metadata targets are refused unless
    # explicitly allowlisted or the local/test override is enabled.
    outbound_allowed_hosts: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "OUTBOUND_ALLOWED_HOSTS",
            "outbound_allowed_hosts",
        ),
    )
    outbound_allow_private_networks: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "OUTBOUND_ALLOW_PRIVATE_NETWORKS",
            "OG_OUTBOUND_ALLOW_PRIVATE",
            "outbound_allow_private_networks",
        ),
    )
    # Guardrails: deterministic input/output rules, see docs/guardrails.md.
    guardrails: list[dict[str, object]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("GUARDRAILS_JSON", "guardrails"),
    )
    guardrail_execution: str = Field(
        default="sequential",
        validation_alias=AliasChoices("GUARDRAIL_EXECUTION", "guardrail_execution"),
    )

    # Observability
    enable_metrics: bool = Field(default=True)
    log_level: str = Field(default="INFO")

    # Request traces (ADR-010 / issue #141).
    # ``trace_enabled`` is tri-state: unset (None) records metadata by
    # default and allows the runtime/dashboard toggle; an explicit
    # ``TRACE_ENABLED=true|false`` pins recording and the toggle is
    # refused.
    trace_enabled: bool | None = Field(default=None)
    trace_capture_text: bool = Field(default=False)
    trace_store: str = Field(default="auto")
    trace_db_path: str = Field(default=".opengateway/traces.sqlite3")
    trace_retention_days: float = Field(default=30.0)
    trace_retention_bytes: int = Field(default=512 * 1024 * 1024)
    trace_retention_max_count: int | None = Field(default=None)
    trace_sweep_interval_seconds: float = Field(default=0.0)
    trace_recording_refresh_seconds: float = Field(
        default=1.0,
        validation_alias=AliasChoices(
            "TRACE_RECORDING_REFRESH_SECONDS", "trace_recording_refresh_seconds"
        ),
    )
    # Background retention sweeps run in every replica even when no writes
    # occur. ``0`` disables the timer (startup sweep still runs).
    retention_sweep_interval_seconds: float = Field(
        default=60.0,
        validation_alias=AliasChoices(
            "RETENTION_SWEEP_INTERVAL_SECONDS", "retention_sweep_interval_seconds"
        ),
    )

    # Stored OpenAI Responses state (issue #128). Responses are stored by
    # default and available through ``previous_response_id`` until the TTL
    # elapses or the entry is replaced/deleted.
    response_store_ttl_seconds: float = Field(
        default=86_400.0,
        validation_alias=AliasChoices(
            "RESPONSE_STORE_TTL_SECONDS",
            "RESPONSES_STORE_TTL_SECONDS",
            "RESPONSE_TTL_SECONDS",
            "response_store_ttl_seconds",
            "responses_ttl_seconds",
        ),
    )
    response_store_path: str = Field(
        default=".opengateway/responses.sqlite3",
        validation_alias=AliasChoices(
            "RESPONSE_STORE_PATH",
            "RESPONSES_STORE_PATH",
            "response_store_path",
        ),
    )
    response_store: str = Field(
        default="auto",
        validation_alias=AliasChoices("RESPONSE_STORE", "response_store"),
    )
    response_store_purge_interval_seconds: float = Field(
        default=60.0,
        validation_alias=AliasChoices(
            "RESPONSE_STORE_PURGE_INTERVAL_SECONDS",
            "response_store_purge_interval_seconds",
        ),
    )

    # Gemini Files API limits (issue #130), scoped per authenticating key.
    gemini_files_max_file_bytes: int = Field(
        default=20 * 1024 * 1024,
        validation_alias=AliasChoices(
            "GEMINI_FILES_MAX_FILE_BYTES",
            "GEMINI_FILES_MAX_FILE_SIZE",
            "GEMINI_FILES_MAX_UPLOAD_BYTES",
            "GEMINI_FILE_MAX_BYTES",
            "gemini_files_max_file_bytes",
        ),
    )
    gemini_files_max_bytes: int = Field(
        default=100 * 1024 * 1024,
        validation_alias=AliasChoices(
            "GEMINI_FILES_MAX_BYTES",
            "GEMINI_FILES_MAX_TOTAL_BYTES",
            "GEMINI_FILES_TOTAL_BYTES",
            "gemini_files_max_bytes",
        ),
    )
    gemini_files_max_count: int = Field(
        default=100,
        validation_alias=AliasChoices(
            "GEMINI_FILES_MAX_COUNT",
            "GEMINI_FILE_MAX_COUNT",
            "gemini_files_max_count",
        ),
    )

    # Request body parsing limits (JSON endpoints).
    max_json_body_bytes: int = Field(
        default=10 * 1024 * 1024,
        validation_alias=AliasChoices(
            "MAX_JSON_BODY_BYTES",
            "MAX_REQUEST_BODY_BYTES",
            "max_json_body_bytes",
        ),
    )
    max_json_depth: int = Field(
        default=64,
        validation_alias=AliasChoices("MAX_JSON_DEPTH", "max_json_depth"),
    )
    # Compressed request bodies (gzip/deflate/brotli) are decoded with bounded
    # streaming decompression. Raw and decoded sizes, encoding layers and
    # expansion ratio are all capped to blunt zip bombs.
    max_decompressed_body_bytes: int = Field(
        default=32 * 1024 * 1024,
        validation_alias=AliasChoices(
            "MAX_DECOMPRESSED_BODY_BYTES",
            "MAX_JSON_DECOMPRESSED_BYTES",
            "max_decompressed_body_bytes",
        ),
    )
    max_compression_ratio: float = Field(
        default=100.0,
        validation_alias=AliasChoices(
            "MAX_COMPRESSION_RATIO",
            "MAX_DECOMPRESS_RATIO",
            "max_compression_ratio",
        ),
    )
    max_content_encoding_layers: int = Field(
        default=1,
        ge=1,
        le=4,
        validation_alias=AliasChoices(
            "MAX_CONTENT_ENCODING_LAYERS",
            "max_content_encoding_layers",
        ),
    )
    # Allowed media types for JSON request bodies. application/*+json is also
    # accepted. Other routes (for example Gemini multipart uploads) opt out.
    json_content_types: list[str] = Field(
        default_factory=lambda: ["application/json"],
        validation_alias=AliasChoices("JSON_CONTENT_TYPES", "json_content_types"),
    )

    # Trace ingest (ADR-010 / issue #142): write-only token for
    # POST /observability/v1/traces. It is never accepted on read routes.
    trace_ingest_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "TRACE_INGEST_TOKEN",
            "OBSERVABILITY_INGEST_TOKEN",
            "OTEL_INGEST_TOKEN",
            "TRACE_INGEST_API_KEY",
            "OG_INGEST_TOKEN",
            "trace_ingest_token",
        ),
    )
    trace_ingest_workspace_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "TRACE_INGEST_WORKSPACE_ID",
            "OTEL_INGEST_WORKSPACE_ID",
            "trace_ingest_workspace_id",
        ),
    )

    # OpenTelemetry OTLP/HTTP export (ADR-010 / issue #142). Standard
    # OTEL_EXPORTER_OTLP_* names are honoured so existing collector
    # configuration keeps working. The generic endpoint gets /v1/traces
    # appended unless it already ends with that path.
    otel_service_name: str = Field(
        default="opengateway",
        validation_alias=AliasChoices("OTEL_SERVICE_NAME", "otel_service_name"),
    )
    otel_exporter_otlp_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_ENDPOINT", "otel_exporter_otlp_endpoint"),
    )
    otel_exporter_otlp_traces_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "otel_exporter_otlp_traces_endpoint",
        ),
    )
    otel_exporter_otlp_headers: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_HEADERS", "otel_exporter_otlp_headers"),
    )
    otel_exporter_otlp_traces_headers: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
            "otel_exporter_otlp_traces_headers",
        ),
    )
    # Standard OTEL_EXPORTER_OTLP_TIMEOUT is milliseconds; the explicit
    # seconds setting wins when both are set. Export timeout is capped at
    # 10 seconds so a slow collector can never hold a worker forever.
    otel_exporter_otlp_timeout: float | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_TIMEOUT", "otel_exporter_otlp_timeout"),
    )
    otel_exporter_otlp_timeout_seconds: float | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TIMEOUT_SECONDS",
            "OTEL_EXPORT_TIMEOUT_SECONDS",
            "OTEL_EXPORT_TIMEOUT",
            "otel_exporter_otlp_timeout_seconds",
        ),
    )
    otel_max_inflight: int = Field(
        default=64,
        validation_alias=AliasChoices(
            "OTEL_MAX_INFLIGHT",
            "OTEL_EXPORT_MAX_INFLIGHT",
            "OTEL_EXPORT_MAX_IN_FLIGHT",
            "otel_max_inflight",
        ),
    )
    otel_drains: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_DRAINS", "otel_drains"),
    )
    otel_sdk_disabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("OTEL_SDK_DISABLED", "otel_sdk_disabled"),
    )

    # Control-plane audit log (ADR-010 / issue #142). This records
    # configuration/access changes and authentication attempts, never
    # model request bodies or provider responses.
    audit_enabled: bool = Field(default=True)
    audit_store: str = Field(default="auto")
    audit_db_path: str = Field(default=".opengateway/audit.sqlite3")
    audit_retention_days: float = Field(
        default=365.0,
        validation_alias=AliasChoices(
            "AUDIT_RETENTION_DAYS",
            "AUDIT_MAX_AGE_DAYS",
            "audit_retention_days",
        ),
    )
    audit_retention_max_events: int | None = Field(
        default=100_000,
        validation_alias=AliasChoices(
            "AUDIT_RETENTION_MAX_EVENTS",
            "AUDIT_MAX_EVENTS",
            "AUDIT_RETENTION_EVENTS",
            "audit_retention_max_events",
        ),
    )
    audit_retention_max_count: int | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "AUDIT_RETENTION_MAX_COUNT",
            "audit_retention_max_count",
        ),
    )
    audit_sweep_interval_seconds: float = Field(default=0.0)

    @field_validator("hosted_providers")
    @classmethod
    def validate_hosted_providers(
        cls, entries: dict[str, HostedProvider]
    ) -> dict[str, HostedProvider]:
        from opengateway.providers.registry import HOSTED_BASE_URLS

        for name, entry in entries.items():
            if name in HOSTED_BASE_URLS:
                continue
            if not name.startswith("hosted_") or not name.isidentifier() or not entry.base_url:
                raise ValueError("Custom hosted providers require a hosted_ name and base_url")
        return entries

    @field_validator("routes", mode="before")
    @classmethod
    def _parse_routes(cls, value: object) -> object:
        """Accept ``ROUTES_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "ROUTES_JSON")

    @field_validator("models", mode="before")
    @classmethod
    def _parse_models(cls, value: object) -> object:
        """Accept ``MODELS_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "MODELS_JSON")

    @field_validator("providers", mode="before")
    @classmethod
    def _parse_providers(cls, value: object) -> object:
        """Accept ``PROVIDERS_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "PROVIDERS_JSON")

    @field_validator("alert_thresholds", mode="before")
    @classmethod
    def _parse_alert_thresholds(cls, value: object) -> object:
        """Accept JSON, CSV text or an already-parsed list of percentages."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return [50.0, 80.0, 100.0]
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = [part.strip() for part in stripped.split(",") if part.strip()]
            if not isinstance(parsed, list):
                raise ValueError("ALERT_THRESHOLDS must be a JSON array or comma-separated list")
            return parsed
        return value

    @field_validator("strategies", mode="before")
    @classmethod
    def _parse_strategies(cls, value: object) -> object:
        """Accept ``STRATEGIES_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "STRATEGIES_JSON")

    @field_validator("routers", mode="before")
    @classmethod
    def _parse_routers(cls, value: object) -> object:
        """Accept ``ROUTERS_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "ROUTERS_JSON")

    @field_validator("benchmarks", mode="before")
    @classmethod
    def _parse_benchmarks(cls, value: object) -> object:
        """Accept ``BENCHMARKS_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "BENCHMARKS_JSON")

    @field_validator("guardrails", mode="before")
    @classmethod
    def _parse_guardrails(cls, value: object) -> object:
        """Accept ``GUARDRAILS_JSON`` as a JSON string or an already-parsed list."""
        return _parse_json_array(value, "GUARDRAILS_JSON")

    @field_validator("guardrail_execution", mode="after")
    @classmethod
    def _validate_guardrail_execution(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in {"sequential", "parallel"}:
            raise ValueError("GUARDRAIL_EXECUTION must be sequential or parallel")
        return cleaned

    @field_validator("outbound_allowed_hosts", mode="before")
    @classmethod
    def _parse_outbound_allowed_hosts(cls, value: object) -> object:
        return _parse_alert_webhook_allowed_hosts_value(value, "OUTBOUND_ALLOWED_HOSTS")

    @field_validator("outbound_allowed_hosts", mode="after")
    @classmethod
    def _normalize_outbound_allowed_hosts(cls, value: list[str]) -> list[str]:
        return _normalize_host_list(value, "OUTBOUND_ALLOWED_HOSTS")

    @field_validator("json_content_types", mode="before")
    @classmethod
    def _parse_json_content_types(cls, value: object) -> object:
        return _parse_alert_webhook_allowed_hosts_value(value, "JSON_CONTENT_TYPES")

    @field_validator("provider_key_pools", mode="before")
    @classmethod
    def _parse_key_pools(cls, value: object) -> object:
        """Accept ``PROVIDER_KEY_POOLS_JSON`` as JSON text or a parsed list."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"PROVIDER_KEY_POOLS_JSON is not valid JSON: {exc}") from exc
            if isinstance(parsed, dict):
                parsed = parsed.get("key_pools", parsed.get("pools"))
            if not isinstance(parsed, list):
                raise ValueError("PROVIDER_KEY_POOLS_JSON must be a JSON array of key pools")
            return parsed
        return value

    @field_validator("provider_key_pools", mode="after")
    @classmethod
    def _unique_key_pool_providers(cls, value: list[KeyPool]) -> list[KeyPool]:
        seen: set[str] = set()
        for pool in value:
            if pool.provider in seen:
                raise ValueError(f"duplicate key pool for provider: {pool.provider}")
            seen.add(pool.provider)
        return value

    @field_validator("workload_identities", mode="before")
    @classmethod
    def _parse_workload_identities(cls, value: object) -> object:
        """Accept ``WORKLOAD_IDENTITIES_JSON`` as JSON text or a parsed list."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"WORKLOAD_IDENTITIES_JSON is not valid JSON: {exc}") from exc
            if isinstance(parsed, dict):
                parsed = parsed.get("workload_identities")
            if not isinstance(parsed, list):
                raise ValueError("WORKLOAD_IDENTITIES_JSON must be a JSON array of principals")
            return parsed
        return value

    @field_validator("workload_identities", mode="after")
    @classmethod
    def _validate_principals(
        cls, value: list[WorkloadIdentityPrincipal]
    ) -> list[WorkloadIdentityPrincipal]:
        return validate_workload_identities(value)

    @field_validator("alert_webhook_allowed_hosts", mode="before")
    @classmethod
    def _parse_alert_webhook_allowed_hosts(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"ALERT_WEBHOOK_ALLOWED_HOSTS is not valid JSON: {exc}"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("ALERT_WEBHOOK_ALLOWED_HOSTS must be a list")
                return parsed
            return [part.strip() for part in stripped.split(",") if part.strip()]
        return value

    @field_validator("alert_webhook_allowed_hosts", mode="after")
    @classmethod
    def _normalize_alert_webhook_allowed_hosts(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("ALERT_WEBHOOK_ALLOWED_HOSTS entries must be non-empty strings")
            host = item.strip().lower().rstrip(".")
            if "/" in host or " " in host or "@" in host:
                raise ValueError("ALERT_WEBHOOK_ALLOWED_HOSTS entries must be hostnames")
            if host not in cleaned:
                cleaned.append(host)
        return cleaned

    @field_validator("sso_preset", mode="after")
    @classmethod
    def _validate_sso_preset(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in {"generic", "entra", "okta"}:
            raise ValueError("SSO_PRESET must be generic, entra or okta")
        return cleaned

    @field_validator("sso_account_linking", mode="after")
    @classmethod
    def _validate_sso_linking(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in {"verified_email", "disabled"}:
            raise ValueError("SSO_ACCOUNT_LINKING must be verified_email or disabled")
        return cleaned

    @field_validator("sso_group_role_map", mode="before")
    @classmethod
    def _parse_group_role_map(cls, value: object) -> object:
        if value is None or value == "":
            return {}
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"SSO_GROUP_ROLE_MAP_JSON is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("SSO_GROUP_ROLE_MAP_JSON must be a JSON object")
            return parsed
        if not isinstance(value, dict):
            raise ValueError("SSO_GROUP_ROLE_MAP_JSON must be a JSON object")
        return value

    @field_validator("sso_allowed_email_domains", mode="before")
    @classmethod
    def _parse_allowed_email_domains(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"SSO_ALLOWED_EMAIL_DOMAINS is not valid JSON: {exc}") from exc
                if not isinstance(parsed, list):
                    raise ValueError("SSO_ALLOWED_EMAIL_DOMAINS must be a list")
                return parsed
            return [part.strip() for part in stripped.split(",") if part.strip()]
        return value

    @field_validator("sso_allowed_email_domains", mode="after")
    @classmethod
    def _normalize_allowed_email_domains(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("SSO_ALLOWED_EMAIL_DOMAINS entries must be non-empty strings")
            domain = item.strip().lower().lstrip("@")
            if "@" in domain or "/" in domain or " " in domain:
                raise ValueError("SSO_ALLOWED_EMAIL_DOMAINS entries must be domain names")
            if domain not in cleaned:
                cleaned.append(domain)
        return cleaned

    @field_validator("sso_default_org_role", mode="after")
    @classmethod
    def _validate_default_org_role(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        cleaned = value.strip().lower()
        if cleaned not in {"owner", "admin", "viewer", "member"}:
            raise ValueError("SSO_DEFAULT_ORG_ROLE must be owner, admin, viewer, member or unset")
        return cleaned

    @field_validator("sso_session_ttl_hours", mode="after")
    @classmethod
    def _validate_sso_session_ttl(cls, value: int) -> int:
        if value < 1 or value > 24 * 30:
            raise ValueError("SSO_SESSION_TTL_HOURS must be between 1 and 720")
        return value

    @model_validator(mode="after")
    def check_local_routes(self) -> Self:
        for rule in self.routes:
            for provider in (rule.primary, rule.fallback):
                name = (provider or "").removeprefix("opengateway.providers.")
                if name in get_args(LocalName) and name not in self.local_servers:
                    raise ValueError(f"Missing LOCAL_SERVERS entry for {name}")
        return self

    @property
    def database_url_str(self) -> str | None:
        return str(self.database_url) if self.database_url else None

    @property
    def redis_url_str(self) -> str | None:
        return str(self.redis_url) if self.redis_url else None


def _parse_alert_webhook_allowed_hosts_value(value: object, name: str) -> object:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{name} is not valid JSON: {exc}") from exc
            if not isinstance(parsed, list):
                raise ValueError(f"{name} must be a list")
            return parsed
        return [part.strip() for part in stripped.split(",") if part.strip()]
    return value


def _normalize_host_list(value: list[str], name: str) -> list[str]:
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name} entries must be non-empty strings")
        host = item.strip().lower().rstrip(".")
        if "/" in host or " " in host or "@" in host:
            raise ValueError(f"{name} entries must be hostnames")
        if host not in cleaned:
            cleaned.append(host)
    return cleaned


def _parse_json_array(value: object, name: str) -> object:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list):
            raise ValueError(f"{name} must be a JSON array of route objects")
        return parsed
    return value


INSECURE_DEFAULT_ROOT_KEYS = frozenset({"sk-root-change-me"})
MIN_ROOT_KEY_LENGTH = 12


class InsecureConfigurationError(RuntimeError):
    """The gateway refused to start with an unsafe security configuration."""


def insecure_root_key_reason(root_key: str) -> str | None:
    """Return why ``root_key`` is unsafe, or ``None`` when it is acceptable."""
    value = str(root_key or "")
    if not value.strip():
        return "ROOT_KEY is not set"
    if value in INSECURE_DEFAULT_ROOT_KEYS:
        return "ROOT_KEY is set to the publicly known default sk-root-change-me"
    if len(value) < MIN_ROOT_KEY_LENGTH:
        return f"ROOT_KEY must be at least {MIN_ROOT_KEY_LENGTH} characters"
    if len(set(value)) < 4:
        return "ROOT_KEY does not have enough character variety"
    return None


def validate_startup_security(settings: Settings | None = None) -> None:
    """Fail closed when the gateway would start with an insecure root key."""
    resolved = settings or get_settings()
    reason = insecure_root_key_reason(resolved.root_key)
    if reason is None or resolved.allow_insecure_dev_defaults:
        from opengateway.guardrails import validate_guardrail_settings

        validate_guardrail_settings(resolved)
        return
    raise InsecureConfigurationError(
        f"refusing to start with insecure configuration: {reason}. "
        "Set a strong ROOT_KEY, or set OG_ALLOW_INSECURE_DEV_DEFAULTS=1 for local "
        "development only."
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    """Clear the process-cached settings and all derived hot-path caches."""
    from opengateway.hotpath import reload_settings as _reload

    _reload()
    return get_settings()
