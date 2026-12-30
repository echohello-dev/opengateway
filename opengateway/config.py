from __future__ import annotations

import json
from functools import lru_cache
from typing import Literal, Self, get_args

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
from pydantic_settings import BaseSettings, SettingsConfigDict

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

    # Auth
    root_key: str = Field(default="sk-root-change-me")
    require_auth: bool = Field(default=True)

    # Database (unset = root-key-only auth, no persistence)
    database_url: str | None = Field(default=None)

    # Redis (unset = no distributed rate limiting)
    redis_url: str | None = Field(default=None)

    # Providers
    hosted_providers: dict[str, HostedProvider] = Field(default_factory=dict)
    openai_api_key: str | None = Field(default=None)
    anthropic_api_key: str | None = Field(default=None)
    openai_base_url: str | None = Field(default=None)
    anthropic_base_url: str | None = Field(default=None)
    default_timeout: int = Field(default=60)

    # Routes (empty list = prefix-based fallback; see RouteRule docstring).
    # Aliases ``ROUTES_JSON`` for the env var name, falls back to the
    # field name ``routes`` so tests can also construct ``Settings``
    # directly with ``routes=[...]``.
    routes: list[RouteRule] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ROUTES_JSON", "routes"),
    )

    # Observability
    enable_metrics: bool = Field(default=True)
    log_level: str = Field(default="INFO")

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
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"ROUTES_JSON is not valid JSON: {exc}") from exc
            if not isinstance(parsed, list):
                raise ValueError("ROUTES_JSON must be a JSON array of route objects")
            return parsed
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


@lru_cache
def get_settings() -> Settings:
    return Settings()
