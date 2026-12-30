"""Models and provider registry for the encrypted provider credential store.

Credential names follow each provider's environment variable name (for
example ``OPENAI_API_KEY``) so an operator can save a credential under
the same name it would have in the environment and listings report a
single, predictable source (``store``, ``environment`` or ``unset``).

The provider registry below also declares companion credentials (region,
project, resource name, base URL, ...). Companion credentials use the
``companion`` kind and follow the same store-over-environment precedence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CredentialKind = Literal["key", "companion", "bearer-token", "slot"]
CREDENTIAL_KINDS: tuple[CredentialKind, ...] = ("key", "companion", "bearer-token", "slot")

SUPPORTED_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "bedrock", "vertex")
SUPPORTED_WORKLOAD_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "bedrock", "vertex")

_CREDENTIAL_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


@dataclass(frozen=True, slots=True)
class ProviderCredentialSpec:
    """One known provider credential name and its default kind."""

    provider: str
    name: str
    kind: CredentialKind
    description: str


# The canonical env-var credential names per provider. Arbitrary extra
# names (for example pool slot credentials like ``OPENAI_API_KEY_1``)
# can still be saved by supplying an explicit kind.
PROVIDER_CREDENTIAL_SPECS: dict[str, tuple[ProviderCredentialSpec, ...]] = {
    "openai": (
        ProviderCredentialSpec("openai", "OPENAI_API_KEY", "key", "OpenAI API key."),
        ProviderCredentialSpec(
            "openai", "OPENAI_PROJECT_ID", "companion", "OpenAI project identifier."
        ),
        ProviderCredentialSpec(
            "openai", "OPENAI_ORGANIZATION", "companion", "OpenAI organization identifier."
        ),
        ProviderCredentialSpec(
            "openai", "OPENAI_BASE_URL", "companion", "OpenAI-compatible API base URL."
        ),
    ),
    "anthropic": (
        ProviderCredentialSpec("anthropic", "ANTHROPIC_API_KEY", "key", "Anthropic API key."),
        ProviderCredentialSpec(
            "anthropic", "ANTHROPIC_BASE_URL", "companion", "Anthropic API base URL."
        ),
        ProviderCredentialSpec(
            "anthropic", "ANTHROPIC_VERSION", "companion", "Anthropic API version header."
        ),
    ),
    "bedrock": (
        ProviderCredentialSpec(
            "bedrock",
            "AWS_BEARER_TOKEN_BEDROCK",
            "bearer-token",
            "Bedrock API bearer token.",
        ),
        ProviderCredentialSpec("bedrock", "AWS_ACCESS_KEY_ID", "key", "AWS access key identifier."),
        ProviderCredentialSpec("bedrock", "AWS_SECRET_ACCESS_KEY", "key", "AWS secret access key."),
        ProviderCredentialSpec(
            "bedrock", "AWS_SESSION_TOKEN", "slot", "Temporary AWS session token."
        ),
        ProviderCredentialSpec("bedrock", "AWS_REGION", "companion", "AWS region."),
        ProviderCredentialSpec("bedrock", "AWS_ROLE_ARN", "companion", "AWS role ARN."),
        ProviderCredentialSpec(
            "bedrock",
            "AWS_WEB_IDENTITY_TOKEN_FILE",
            "slot",
            "Workload identity token file path.",
        ),
    ),
    "vertex": (
        ProviderCredentialSpec(
            "vertex", "VERTEX_ACCESS_TOKEN", "bearer-token", "Vertex access token."
        ),
        ProviderCredentialSpec(
            "vertex", "VERTEX_PROJECT", "companion", "Google Cloud project identifier."
        ),
        ProviderCredentialSpec(
            "vertex", "VERTEX_LOCATION", "companion", "Google Cloud region/location."
        ),
        ProviderCredentialSpec(
            "vertex",
            "VERTEX_RESOURCE_NAME",
            "companion",
            "Vertex resource name.",
        ),
        ProviderCredentialSpec(
            "vertex",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "slot",
            "Google application credentials file path.",
        ),
    ),
}

# The credential name used for unpinned (single-key) provider dispatch.
PRIMARY_PROVIDER_CREDENTIALS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "bedrock": "AWS_BEARER_TOKEN_BEDROCK",
    "vertex": "VERTEX_ACCESS_TOKEN",
}

_BASE_URL_CREDENTIALS: dict[str, str] = {
    "opengateway.providers.openai": "OPENAI_BASE_URL",
    "openai": "OPENAI_BASE_URL",
    "opengateway.providers.anthropic": "ANTHROPIC_BASE_URL",
    "anthropic": "ANTHROPIC_BASE_URL",
}


def provider_from_module(provider_module: str) -> str:
    """Return the short provider name for a module path or short name."""
    if not provider_module:
        return ""
    name = provider_module.rsplit(".", 1)[-1]
    return name


def known_provider(name: str) -> bool:
    return name in PROVIDER_CREDENTIAL_SPECS


def credential_spec(provider: str, name: str) -> ProviderCredentialSpec | None:
    for spec in PROVIDER_CREDENTIAL_SPECS.get(provider, ()):
        if spec.name == name:
            return spec
    return None


def default_kind_for(provider: str, name: str) -> CredentialKind | None:
    spec = credential_spec(provider, name)
    return spec.kind if spec is not None else None


def validate_credential_name(name: str) -> str:
    if not isinstance(name, str) or not _CREDENTIAL_NAME_RE.match(name):
        raise ValueError(
            "credential name must be an upper-case environment variable name "
            "(letters, digits and underscores, starting with a letter)"
        )
    return name


def validate_provider(provider: str) -> str:
    if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
        raise ValueError("provider must be a lower-case provider slug")
    return provider


@dataclass(frozen=True, slots=True)
class CredentialSummary:
    """Secret-free view of one credential name."""

    name: str
    provider: str
    kind: CredentialKind
    source: Literal["store", "environment", "unset"]
    updated_at: str | None = None
    companion_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "kind": self.kind,
            "source": self.source,
            "updated_at": self.updated_at,
            "companion_keys": list(self.companion_keys),
        }


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    """Resolved credential value. ``repr`` never includes the value."""

    name: str
    value: str = field(repr=False)
    source: Literal["store", "environment"]

    def __repr__(self) -> str:  # pragma: no cover - safety guard tested via str
        return f"ResolvedCredential(name={self.name!r}, source={self.source!r}, value=<redacted>)"


class KeyPoolEntry(BaseModel):
    """One provider key-pool entry.

    ``availability`` is either ``"global"`` (the default) or a non-empty
    list of workspace ids allowed to use this entry.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    credential: str = Field(min_length=1)
    availability: Literal["global"] | list[str] = "global"
    weight: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)

    @field_validator("credential")
    @classmethod
    def _validate_credential(cls, value: str) -> str:
        return validate_credential_name(value)

    @field_validator("availability", mode="before")
    @classmethod
    def _normalise_availability(cls, value: object) -> object:
        if value is None:
            return "global"
        if isinstance(value, str):
            if value.strip().lower() == "global":
                return "global"
            raise ValueError("availability must be 'global' or a list of workspace ids")
        if isinstance(value, list):
            cleaned: list[str] = []
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("availability workspace ids must be non-empty strings")
                cleaned.append(item.strip())
            if not cleaned:
                raise ValueError("availability workspace allow-list must not be empty")
            return cleaned
        raise ValueError("availability must be 'global' or a list of workspace ids")

    def allows_workspace(self, workspace_id: str | None) -> bool:
        if self.availability == "global":
            return True
        if workspace_id is None:
            return False
        return workspace_id in self.availability


class KeyPool(BaseModel):
    """One provider's key pool configuration."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    strategy: Literal["fill-first", "rotate", "weighted", "health-aware"] = "fill-first"
    entries: list[KeyPoolEntry] = Field(min_length=1)
    cooldown_seconds: float = Field(default=60.0, ge=0.0)
    failure_rate_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    min_requests: int = Field(default=5, ge=1)
    failure_window_seconds: float = Field(default=60.0, ge=0.0)
    affinity_ttl_seconds: float = Field(default=300.0, ge=0.0)

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        return validate_provider(value)

    @model_validator(mode="after")
    def _unique_entries(self) -> KeyPool:
        seen: set[str] = set()
        for entry in self.entries:
            if entry.id in seen:
                raise ValueError(f"duplicate key-pool entry id: {entry.id}")
            seen.add(entry.id)
        return self


class WorkloadIdentityPrincipal(BaseModel):
    """A workload identity principal for one provider.

    A configured principal takes precedence over stored and environment
    credentials for that provider and never falls back to them when the
    exchange fails.
    """

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    provider: Literal["openai", "anthropic", "bedrock", "vertex"]
    token_file: str = Field(min_length=1)
    audience: str | None = None
    role_arn: str | None = None
    exchange_url: str | None = None
    subject_token_type: str = "urn:ietf:params:oauth:token-type:jwt"
    region: str | None = None
    project: str | None = None
    session_name: str = "opengateway"

    @model_validator(mode="after")
    def _validate_provider_fields(self) -> WorkloadIdentityPrincipal:
        if self.id is None:
            self.id = self.provider
        if not self.id or not self.id.strip():
            raise ValueError("workload identity principal id must not be empty")
        if self.provider == "bedrock" and not self.role_arn:
            raise ValueError("bedrock workload identity principal requires role_arn")
        if self.provider == "vertex" and not (self.audience or self.project):
            raise ValueError("vertex workload identity principal requires audience or project")
        if self.provider in {"openai", "anthropic"} and not (self.audience or self.exchange_url):
            raise ValueError(
                f"{self.provider} workload identity principal requires audience or exchange_url"
            )
        return self


def validate_workload_identities(
    principals: list[WorkloadIdentityPrincipal],
) -> list[WorkloadIdentityPrincipal]:
    """Validate a list of principals: unique ids and one per provider."""
    seen_ids: set[str] = set()
    seen_providers: set[str] = set()
    for principal in principals:
        pid = principal.id or principal.provider
        if pid in seen_ids:
            raise ValueError(f"duplicate workload identity principal id: {pid}")
        if principal.provider in seen_providers:
            raise ValueError(
                f"duplicate workload identity principal for provider: {principal.provider}"
            )
        seen_ids.add(pid)
        seen_providers.add(principal.provider)
    return principals
