"""Model catalogue, canonical IDs, provider ordering and availability (ADR-006).

The catalogue is bootstrapped from existing configuration:

* ``ROUTES_JSON`` legacy rules (primary + optional fallback) are turned into
  canonical ``<provider>/<model>`` entries with the legacy name kept as an
  alias, preserving primary/fallback order.
* ``MODELS_JSON`` / ``CATALOGUE_JSON`` defines logical models with
  per-dialect routes, ordered provider lists, flags and aliases.
* ``PROVIDERS_JSON`` overrides provider metadata such as enabled state,
  per-provider prices, first-party status and retirement dates.
* When neither ``ROUTES_JSON`` nor ``MODELS_JSON`` is set, a small built-in
  catalogue of common OpenAI/Anthropic models is used for discovery while the
  legacy prefix table still serves arbitrary ``gpt-*`` / ``claude-*`` names.

Nothing in this module calls an upstream provider.
"""

from __future__ import annotations

import importlib
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from opengateway.config import RouteRule, Settings, get_settings
from opengateway.errors import (
    GatewayError,
    InvalidRequestError,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderNotServedError,
)
from opengateway.hotpath import hotpath_generation, invalidate_hotpath_caches
from opengateway.providers.registry import hosted_name

PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
RETIRING_SOON_DAYS = 14
SUPPORTED_DIALECTS = ("openai", "responses", "anthropic", "gemini")
TRUST_REVIEWED = "reviewed"
TRUST_UNREVIEWED = "unreviewed"

# Legacy prefix-based fallback. Mirrors ``opengateway/mojo/main.mojo`` and
# ``opengateway/mojo_bridge/routing.py`` (which Mojo calls) and the
# drift guard in ``tests/test_mojo_bridge.py``.
PREFIX_TO_MODULE = {
    "gpt-": "opengateway.providers.openai",
    "openai/": "opengateway.providers.openai",
    "claude-": "opengateway.providers.anthropic",
    "anthropic/": "opengateway.providers.anthropic",
    "bedrock/": "opengateway.providers.bedrock",
    "amazon.": "opengateway.providers.bedrock",
}


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Static provider metadata used for routing, ordering and availability."""

    id: str
    module: str
    enabled: bool = True
    requires_key: bool = False
    api_key_field: str | None = None
    base_url_field: str | None = None
    api_key_env: str | None = None
    first_party: bool | None = None
    retiring_at: date | None = None


@dataclass(frozen=True, slots=True)
class ProviderOffer:
    """One provider serving a model route."""

    provider: str
    module: str
    upstream_model: str
    input_price_per_1k: float | None = None
    output_price_per_1k: float | None = None
    first_party: bool = False
    retiring_at: date | None = None
    enabled: bool = True
    requires_key: bool = False
    api_key_field: str | None = None
    base_url_field: str | None = None
    api_key_env: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderTarget:
    """A resolved provider attempt for a chat request."""

    provider: str
    module: str
    upstream_model: str


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """One dialect route for a logical model."""

    dialect: str
    providers: tuple[ProviderOffer, ...]
    provider_order_override: tuple[str, ...] | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_price_per_1k: float | None = None
    output_price_per_1k: float | None = None


@dataclass(frozen=True, slots=True)
class ModelEntry:
    """One logical model in the catalogue."""

    id: str
    aliases: tuple[str, ...] = ()
    enabled: bool = True
    listed: bool = True
    trust: str = TRUST_REVIEWED
    custom: bool = False
    routes: Mapping[str, ModelRoute] = field(default_factory=dict)
    source: str = "builtin"
    legacy_rule: RouteRule | None = None

    @property
    def all_ids(self) -> tuple[str, ...]:
        return (self.id, *self.aliases)


@dataclass(frozen=True, slots=True)
class Catalogue:
    """Resolved catalogue plus provider registry."""

    entries: tuple[ModelEntry, ...]
    by_id: Mapping[str, ModelEntry]
    alias_to_id: Mapping[str, str]
    providers: Mapping[str, ProviderSpec]

    def find(self, model: str) -> ModelEntry | None:
        entry = self.by_id.get(model)
        if entry is not None:
            return entry
        canonical = self.alias_to_id.get(model)
        if canonical is not None:
            return self.by_id.get(canonical)
        return None

    def provider_ids(self) -> set[str]:
        ids = set(self.providers)
        for entry in self.entries:
            for route in entry.routes.values():
                for offer in route.providers:
                    ids.add(offer.provider)
        ids.update(self._prefix_provider_ids())
        return ids

    def _prefix_provider_ids(self) -> set[str]:
        return {provider_id_for(module) for module in PREFIX_TO_MODULE.values()}


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """A request model resolved for one dialect."""

    requested: str
    canonical_id: str
    dialect: str
    entry: ModelEntry | None
    route: ModelRoute | None
    offers: tuple[ProviderOffer, ...]
    all_offers: tuple[ProviderOffer, ...]
    provider_order: tuple[str, ...]
    provider_order_override: tuple[str, ...] | None
    trust: str
    selected_model: str | None = None

    @property
    def targets(self) -> tuple[ProviderTarget, ...]:
        return tuple(
            ProviderTarget(
                provider=offer.provider,
                module=offer.module,
                upstream_model=offer.upstream_model,
            )
            for offer in self.offers
        )


# Provider metadata overrides set through the future control plane (#138)
# call these helpers. Keys are (canonical model id, dialect).
_RUNTIME_PROVIDER_ORDER_OVERRIDES: dict[tuple[str, str], tuple[str, ...]] = {}


def clear_runtime_overrides() -> None:
    """Clear all in-process control-plane overrides (used by tests)."""
    _RUNTIME_PROVIDER_ORDER_OVERRIDES.clear()
    invalidate_hotpath_caches()


def set_provider_order(model_id: str, dialect: str, order: list[str] | None) -> None:
    """Operator override for one route; ``None`` resets to the default order."""
    catalogue = get_catalogue()
    entry = catalogue.find(model_id)
    if entry is None:
        raise ModelNotFoundError(f"Unknown model: {model_id}")
    route = entry.routes.get(dialect)
    if route is None:
        raise ModelNotFoundError(f"Unknown model route: {model_id} ({dialect})")
    key = (entry.id, dialect)
    if order is None:
        _RUNTIME_PROVIDER_ORDER_OVERRIDES.pop(key, None)
        invalidate_hotpath_caches()
        return
    validated = _validate_order(order, route)
    _RUNTIME_PROVIDER_ORDER_OVERRIDES[key] = validated
    invalidate_hotpath_caches()


def reset_provider_order(model_id: str, dialect: str) -> None:
    """Reset a route's runtime provider order override to the default."""
    catalogue = get_catalogue()
    entry = catalogue.find(model_id)
    if entry is None:
        raise ModelNotFoundError(f"Unknown model: {model_id}")
    _RUNTIME_PROVIDER_ORDER_OVERRIDES.pop((entry.id, dialect), None)
    invalidate_hotpath_caches()


# ── Provider registry ────────────────────────────────────────────────────────


def _builtin_providers() -> dict[str, ProviderSpec]:
    return {
        "openai": ProviderSpec(
            id="openai",
            module="opengateway.providers.openai",
            requires_key=True,
            api_key_field="openai_api_key",
            base_url_field="openai_base_url",
            api_key_env="OPENAI_API_KEY",
        ),
        "anthropic": ProviderSpec(
            id="anthropic",
            module="opengateway.providers.anthropic",
            requires_key=True,
            api_key_field="anthropic_api_key",
            base_url_field="anthropic_base_url",
            api_key_env="ANTHROPIC_API_KEY",
        ),
        "bedrock": ProviderSpec(
            id="bedrock",
            module="opengateway.providers.bedrock",
            requires_key=False,
        ),
    }


def _parse_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid retirement date: {value}") from exc
    raise ValueError(f"invalid retirement date: {value!r}")


def _parse_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"invalid price: {value!r}")
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid price: {value!r}") from exc


def _parse_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise ValueError(f"invalid boolean: {value!r}")


def _provider_specs(settings: Settings) -> dict[str, ProviderSpec]:
    specs = _builtin_providers()
    for raw in settings.providers:
        if not isinstance(raw, dict):
            raise ValueError("PROVIDERS_JSON entries must be objects")
        provider_id = str(raw.get("id") or raw.get("provider") or "").strip()
        if not provider_id or not PROVIDER_ID_RE.fullmatch(provider_id):
            raise ValueError(f"invalid provider id: {provider_id!r}")
        existing = specs.get(provider_id)
        default_module = existing.module if existing else f"opengateway.providers.{provider_id}"
        enabled = _parse_bool(raw.get("enabled"), existing.enabled if existing else True)
        requires_key = _parse_bool(
            raw.get("requires_key"), existing.requires_key if existing else False
        )
        first_party_raw = raw.get("first_party")
        first_party = None if first_party_raw is None else _parse_bool(first_party_raw, False)
        specs[provider_id] = ProviderSpec(
            id=provider_id,
            module=str(raw.get("module") or default_module),
            enabled=enabled,
            requires_key=requires_key,
            api_key_field=(
                str(raw["api_key_field"])
                if raw.get("api_key_field") is not None
                else (existing.api_key_field if existing else None)
            ),
            base_url_field=(
                str(raw["base_url_field"])
                if raw.get("base_url_field") is not None
                else (existing.base_url_field if existing else None)
            ),
            api_key_env=(
                str(raw["api_key_env"])
                if raw.get("api_key_env") is not None
                else (existing.api_key_env if existing else None)
            ),
            first_party=first_party
            if raw.get("first_party") is not None
            else (existing.first_party if existing else None),
            retiring_at=(
                _parse_date(raw["retiring_at"])
                if "retiring_at" in raw
                else (existing.retiring_at if existing else None)
            ),
        )
    return specs


def provider_id_for(provider: str) -> str:
    """Short provider ID for a short name or fully-qualified module path."""
    if "." in provider:
        return provider.rsplit(".", 1)[-1]
    return provider


def module_for_provider(provider: str) -> str:
    """Fully-qualified module for a short provider name or module path."""
    if "." in provider:
        return provider
    return f"opengateway.providers.{provider}"


def prefix_to_module(model: str) -> str:
    for prefix, module in PREFIX_TO_MODULE.items():
        if model.startswith(prefix):
            return module
    return ""


def _spec_for_module(module: str, specs: Mapping[str, ProviderSpec]) -> ProviderSpec | None:
    for spec in specs.values():
        if spec.module == module:
            return spec
    return None


def provider_requires_key(provider_module: str, settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    specs = _provider_specs(settings)
    spec = _spec_for_module(provider_module, specs)
    if spec is not None:
        return spec.requires_key
    if hosted_name(provider_module):
        return True
    # Backwards-compatible behaviour for shipped keyed adapters.
    return provider_module in {
        "opengateway.providers.openai",
        "opengateway.providers.anthropic",
    }


def configured_api_key_for_module(
    provider_module: str, settings: Settings | None = None
) -> str | None:
    """Direct environment/settings API key for a module from provider metadata.

    Used as a compatibility fallback alongside the credential store/service
    for custom provider modules that map to a built-in provider ID via
    ``PROVIDERS_JSON``.
    """
    settings = settings or get_settings()
    specs = _provider_specs(settings)
    spec = _spec_for_module(provider_module, specs)
    if spec is None and (name := hosted_name(provider_module)):
        entry = settings.hosted_providers.get(name)
        return (entry.api_key.get_secret_value().strip() or None) if entry else None
    if spec is not None:
        if spec.api_key_field:
            value = getattr(settings, spec.api_key_field, None)
            if value:
                return str(value)
        if spec.api_key_env:
            env_value = os.environ.get(spec.api_key_env)
            if env_value:
                return env_value
    return resolve_provider_api_key_for_module(provider_module, settings)


def provider_key_configured(
    *,
    api_key_field: str | None,
    api_key_env: str | None,
    settings: Settings,
) -> bool:
    if api_key_field:
        value = getattr(settings, api_key_field, None)
        if value:
            return True
    return bool(api_key_env and os.environ.get(api_key_env))


def offer_key_configured(
    offer: ProviderOffer,
    settings: Settings,
    *,
    workspace_id: str | None = None,
) -> bool:
    if not offer.requires_key:
        return True
    # Credential store precedence: workload identity > key pool > stored
    # credential > environment (#137). Avoid network exchanges while building
    # discovery metadata; presence of a principal/pool is enough for the
    # availability state, and preflight validates the rest side-effect-free.
    try:
        from opengateway.credentials.service import get_credential_service

        service = get_credential_service()
        provider = offer.provider or offer.module.rsplit(".", 1)[-1]
        if service._principal_for(provider) is not None:
            return True
        pool = service.find_pool(provider)
        if pool is not None:
            try:
                return bool(
                    service.pool_manager.has_eligible(
                        pool,
                        workspace_id=workspace_id,
                        credential_available=service.has_credential,
                    )
                )
            except Exception:
                pass
        else:
            if (
                service.preflight_provider_credential(offer.module, workspace_id=workspace_id)
                is not None
            ):
                return True
    except Exception:
        pass
    return provider_key_configured(
        api_key_field=offer.api_key_field,
        api_key_env=offer.api_key_env,
        settings=settings,
    )


def resolve_provider_api_key_for_module(
    provider_module: str, settings: Settings | None = None
) -> str | None:
    settings = settings or get_settings()
    specs = _provider_specs(settings)
    spec = _spec_for_module(provider_module, specs)
    field_name = spec.api_key_field if spec is not None else None
    if field_name is None:
        if provider_module == "opengateway.providers.openai":
            field_name = "openai_api_key"
        elif provider_module == "opengateway.providers.anthropic":
            field_name = "anthropic_api_key"
    if field_name is None:
        return None
    value = getattr(settings, field_name, None)
    return str(value) if value else None


def resolve_provider_base_url_for_module(
    provider_module: str, settings: Settings | None = None
) -> str | None:
    settings = settings or get_settings()
    specs = _provider_specs(settings)
    spec = _spec_for_module(provider_module, specs)
    field_name = spec.base_url_field if spec is not None else None
    if field_name is None:
        if provider_module == "opengateway.providers.openai":
            field_name = "openai_base_url"
        elif provider_module == "opengateway.providers.anthropic":
            field_name = "anthropic_base_url"
    if field_name is None:
        return None
    value = getattr(settings, field_name, None)
    if not value:
        return None
    from opengateway.outbound import validate_provider_base_url

    return validate_provider_base_url(str(value), settings)


# ── Provider ordering ────────────────────────────────────────────────────────


def _effective_price(offer: ProviderOffer) -> float | None:
    if offer.input_price_per_1k is None or offer.output_price_per_1k is None:
        return None
    return offer.input_price_per_1k + offer.output_price_per_1k


def is_retiring_soon(offer: ProviderOffer, today: date | None = None) -> bool:
    if offer.retiring_at is None:
        return False
    today = today or date.today()
    return offer.retiring_at <= today + timedelta(days=RETIRING_SOON_DAYS)


def default_provider_order(
    offers: tuple[ProviderOffer, ...], *, today: date | None = None
) -> tuple[ProviderOffer, ...]:
    """Cheapest list price, then first-party, then provider ID.

    Providers retiring within 14 days sort last. Missing prices sort after
    priced offers deterministically (missing flag, first-party, provider ID).
    """
    reference = today or date.today()

    def key(offer: ProviderOffer) -> tuple[bool, bool, float, bool, str]:
        price = _effective_price(offer)
        return (
            is_retiring_soon(offer, reference),
            price is None,
            price if price is not None else 0.0,
            not offer.first_party,
            offer.provider,
        )

    return tuple(sorted(offers, key=key))


def _validate_order(order: list[str], route: ModelRoute) -> tuple[str, ...]:
    provider_ids = [offer.provider for offer in route.providers]
    if len(order) != len(provider_ids) or any(not isinstance(item, str) for item in order):
        raise ValueError("provider order must list every provider for the route exactly once")
    if len(set(order)) != len(order) or set(order) != set(provider_ids):
        raise ValueError("provider order must list every provider for the route exactly once")
    return tuple(order)


def effective_provider_order_override(
    entry: ModelEntry, route: ModelRoute, dialect: str
) -> tuple[str, ...] | None:
    runtime = _RUNTIME_PROVIDER_ORDER_OVERRIDES.get((entry.id, dialect))
    if runtime is not None:
        return runtime
    return route.provider_order_override


def order_route_offers(
    entry: ModelEntry,
    route: ModelRoute,
    dialect: str,
    *,
    today: date | None = None,
) -> tuple[tuple[ProviderOffer, ...], tuple[str, ...] | None]:
    override = effective_provider_order_override(entry, route, dialect)
    if override is None:
        return default_provider_order(route.providers, today=today), None
    by_provider = {offer.provider: offer for offer in route.providers}
    try:
        ordered = tuple(by_provider[provider] for provider in override)
    except KeyError:
        # Stale runtime override after a config reload: fall back to default.
        return default_provider_order(route.providers, today=today), None
    return ordered, override


# ── Building the catalogue ───────────────────────────────────────────────────


def _builtin_models() -> list[dict[str, object]]:
    return [
        {
            "id": "openai/gpt-4o-mini",
            "aliases": ["gpt-4o-mini"],
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "openai",
                            "model": "gpt-4o-mini",
                            "input_price_per_1k": 0.00015,
                            "output_price_per_1k": 0.0006,
                            "first_party": True,
                        }
                    ],
                    "context_window": 128000,
                    "max_output_tokens": 16384,
                    "pricing": {"input_per_1k": 0.00015, "output_per_1k": 0.0006},
                }
            },
        },
        {
            "id": "openai/gpt-4o",
            "aliases": ["gpt-4o"],
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "openai",
                            "model": "gpt-4o",
                            "input_price_per_1k": 0.0025,
                            "output_price_per_1k": 0.01,
                            "first_party": True,
                        }
                    ],
                    "context_window": 128000,
                    "max_output_tokens": 4096,
                    "pricing": {"input_per_1k": 0.0025, "output_per_1k": 0.01},
                }
            },
        },
        {
            "id": "anthropic/claude-3-5-sonnet",
            "aliases": ["claude-3-5-sonnet"],
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "anthropic",
                            "model": "claude-3-5-sonnet",
                            "input_price_per_1k": 0.003,
                            "output_price_per_1k": 0.015,
                            "first_party": True,
                        }
                    ],
                    "context_window": 200000,
                    "max_output_tokens": 8192,
                    "pricing": {"input_per_1k": 0.003, "output_per_1k": 0.015},
                }
            },
        },
        {
            "id": "anthropic/claude-3-5-haiku",
            "aliases": ["claude-3-5-haiku"],
            "routes": {
                "openai": {
                    "providers": [
                        {
                            "provider": "anthropic",
                            "model": "claude-3-5-haiku",
                            "input_price_per_1k": 0.0008,
                            "output_price_per_1k": 0.004,
                            "first_party": True,
                        }
                    ],
                    "context_window": 200000,
                    "max_output_tokens": 8192,
                    "pricing": {"input_per_1k": 0.0008, "output_per_1k": 0.004},
                }
            },
        },
    ]


def _parse_pricing(
    raw: object, *, default_input: float | None = None, default_output: float | None = None
) -> tuple[float | None, float | None]:
    input_price = default_input
    output_price = default_output
    if isinstance(raw, dict):
        input_price = _parse_float(
            raw.get("input_per_1k", raw.get("input_price_per_1k", input_price))
        )
        output_price = _parse_float(
            raw.get("output_per_1k", raw.get("output_price_per_1k", output_price))
        )
    elif raw is not None:
        raise ValueError("pricing must be an object")
    return input_price, output_price


def _default_upstream_model(model_id: str, provider: str) -> str:
    if "/" in model_id:
        _namespace, suffix = model_id.split("/", 1)
        return suffix
    return model_id


def _offer_from_dict(
    raw: dict[str, object],
    *,
    entry_id: str,
    dialect: str,
    specs: Mapping[str, ProviderSpec],
    route_input_price: float | None,
    route_output_price: float | None,
) -> ProviderOffer:
    raw_provider = raw.get("provider") or raw.get("id")
    if not isinstance(raw_provider, str) or not raw_provider:
        raise ValueError(f"provider entry for {entry_id} needs a provider id")
    provider = provider_id_for(raw_provider)
    if not PROVIDER_ID_RE.fullmatch(provider):
        raise ValueError(f"invalid provider id: {raw_provider!r}")
    spec = specs.get(provider)
    module = str(raw.get("module") or (spec.module if spec else module_for_provider(raw_provider)))
    upstream_model = str(raw.get("model") or _default_upstream_model(entry_id, provider))
    input_price = _parse_float(raw.get("input_price_per_1k"))
    output_price = _parse_float(raw.get("output_price_per_1k"))
    if input_price is None:
        input_price = route_input_price
    if output_price is None:
        output_price = route_output_price
    namespace = entry_id.split("/", 1)[0] if "/" in entry_id else provider
    if "first_party" in raw and raw.get("first_party") is not None:
        first_party = _parse_bool(raw.get("first_party"), False)
    elif spec is not None and spec.first_party is not None:
        first_party = spec.first_party
    else:
        first_party = provider == namespace
    retiring_at = (
        _parse_date(raw.get("retiring_at"))
        if "retiring_at" in raw
        else (spec.retiring_at if spec else None)
    )
    offer_enabled = _parse_bool(raw.get("enabled"), True)
    if spec is not None and not spec.enabled:
        offer_enabled = False
    requires_key = _parse_bool(
        raw.get("requires_key"),
        spec.requires_key if spec is not None else False,
    )
    return ProviderOffer(
        provider=provider,
        module=module,
        upstream_model=upstream_model,
        input_price_per_1k=input_price,
        output_price_per_1k=output_price,
        first_party=first_party,
        retiring_at=retiring_at,
        enabled=offer_enabled,
        requires_key=requires_key,
        api_key_field=spec.api_key_field if spec else None,
        base_url_field=spec.base_url_field if spec else None,
        api_key_env=spec.api_key_env if spec else None,
    )


def _parse_route(
    entry_id: str,
    dialect: str,
    raw: object,
    specs: Mapping[str, ProviderSpec],
) -> ModelRoute:
    if not isinstance(raw, dict):
        raise ValueError(f"route {dialect} for {entry_id} must be an object")
    route_input, route_output = _parse_pricing(
        raw.get("pricing"),
        default_input=_parse_float(raw.get("input_price_per_1k")),
        default_output=_parse_float(raw.get("output_price_per_1k")),
    )
    raw_providers = raw.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        raise ValueError(f"route {dialect} for {entry_id} needs a non-empty providers list")
    offers: list[ProviderOffer] = []
    for item in raw_providers:
        if isinstance(item, str):
            item = {"provider": item}
        if not isinstance(item, dict):
            raise ValueError(f"provider entry for {entry_id} must be an object")
        offers.append(
            _offer_from_dict(
                item,
                entry_id=entry_id,
                dialect=dialect,
                specs=specs,
                route_input_price=route_input,
                route_output_price=route_output,
            )
        )
    provider_ids = [offer.provider for offer in offers]
    if len(set(provider_ids)) != len(provider_ids):
        raise ValueError(f"duplicate provider in {entry_id} route {dialect}")
    order_override: tuple[str, ...] | None = None
    if "provider_order" in raw and raw.get("provider_order") is not None:
        raw_order = raw.get("provider_order")
        if not isinstance(raw_order, list) or not all(isinstance(x, str) for x in raw_order):
            raise ValueError(f"provider_order for {entry_id} route {dialect} must be a list")
        order_override = _validate_order(
            list(raw_order),
            ModelRoute(
                dialect=dialect,
                providers=tuple(offers),
                input_price_per_1k=route_input,
                output_price_per_1k=route_output,
            ),
        )
    context_window_raw = raw.get("context_window")
    context_window = (
        int(context_window_raw)  # type: ignore[arg-type]
        if context_window_raw is not None
        else None
    )
    max_output_raw = raw.get("max_output_tokens")
    max_output_tokens = (
        int(max_output_raw)  # type: ignore[arg-type]
        if max_output_raw is not None
        else None
    )
    if route_input is None and route_output is None:
        priced = [
            o
            for o in offers
            if o.input_price_per_1k is not None and o.output_price_per_1k is not None
        ]
        if priced:
            cheapest = min(
                priced,
                key=lambda o: (o.input_price_per_1k or 0.0) + (o.output_price_per_1k or 0.0),
            )
            route_input = cheapest.input_price_per_1k
            route_output = cheapest.output_price_per_1k
    return ModelRoute(
        dialect=dialect,
        providers=tuple(offers),
        provider_order_override=order_override,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_price_per_1k=route_input,
        output_price_per_1k=route_output,
    )


def _parse_model_entry(
    raw: dict[str, object],
    specs: Mapping[str, ProviderSpec],
    *,
    source: str = "models",
) -> ModelEntry:
    entry_id = raw.get("id") or raw.get("model")
    if (
        not isinstance(entry_id, str)
        or not entry_id
        or entry_id.startswith("/")
        or entry_id.endswith("/")
    ):
        raise ValueError(f"MODELS_JSON entry needs a valid id: {entry_id!r}")
    raw_aliases = raw.get("aliases", [])
    if not isinstance(raw_aliases, list) or not all(isinstance(a, str) and a for a in raw_aliases):
        raise ValueError(f"aliases for {entry_id} must be a list of strings")
    aliases = tuple(a for a in raw_aliases if a != entry_id)
    if len(set(aliases)) != len(aliases):
        raise ValueError(f"duplicate alias in {entry_id}")
    custom = _parse_bool(raw.get("custom"), False)
    trust_raw = raw.get("trust")
    if trust_raw is None:
        trust = TRUST_UNREVIEWED if (custom or raw.get("alias_of")) else TRUST_REVIEWED
    else:
        trust = str(trust_raw)
        if trust not in {TRUST_REVIEWED, TRUST_UNREVIEWED}:
            raise ValueError(f"trust for {entry_id} must be reviewed or unreviewed")
    enabled = _parse_bool(raw.get("enabled"), True)
    listed = _parse_bool(raw.get("listed"), True)
    routes_raw = raw.get("routes")
    if routes_raw is None:
        providers_raw = raw.get("providers")
        if providers_raw is not None:
            routes_raw = {"openai": {"providers": providers_raw}}
        elif isinstance(raw.get("route"), dict):
            routes_raw = {"openai": raw["route"]}
        else:
            routes_raw = {}
    if not isinstance(routes_raw, dict):
        raise ValueError(f"routes for {entry_id} must be an object keyed by dialect")
    routes: dict[str, ModelRoute] = {}
    for dialect, route_raw in routes_raw.items():
        dialect_name = str(dialect)
        if not dialect_name:
            raise ValueError(f"empty dialect in {entry_id}")
        routes[dialect_name] = _parse_route(entry_id, dialect_name, route_raw, specs)
    return ModelEntry(
        id=entry_id,
        aliases=aliases,
        enabled=enabled,
        listed=listed,
        trust=trust,
        custom=custom,
        routes=routes,
        source=source,
        legacy_rule=None,
    )


def _legacy_entry(rule: RouteRule, specs: Mapping[str, ProviderSpec]) -> ModelEntry:
    primary_provider = provider_id_for(rule.primary)
    primary_spec = specs.get(primary_provider)
    primary_module = (
        primary_spec.module if primary_spec is not None else module_for_provider(rule.primary)
    )
    model_name = rule.model
    if "/" in model_name:
        canonical_id = model_name
        namespace, suffix = model_name.split("/", 1)
        if namespace in specs or namespace == primary_provider:
            upstream_model = suffix
        else:
            upstream_model = model_name
    else:
        canonical_id = f"{primary_provider}/{model_name}"
        upstream_model = model_name
    namespace = canonical_id.split("/", 1)[0] if "/" in canonical_id else primary_provider
    offers: list[ProviderOffer] = [
        ProviderOffer(
            provider=primary_provider,
            module=primary_module,
            upstream_model=upstream_model,
            input_price_per_1k=rule.input_price_per_1k,
            output_price_per_1k=rule.output_price_per_1k,
            first_party=(
                primary_spec.first_party
                if primary_spec is not None and primary_spec.first_party is not None
                else primary_provider == namespace
            ),
            retiring_at=primary_spec.retiring_at if primary_spec else None,
            enabled=primary_spec.enabled if primary_spec else True,
            requires_key=primary_spec.requires_key if primary_spec else False,
            api_key_field=primary_spec.api_key_field if primary_spec else None,
            base_url_field=primary_spec.base_url_field if primary_spec else None,
            api_key_env=primary_spec.api_key_env if primary_spec else None,
        )
    ]
    order = [primary_provider]
    if rule.fallback:
        fallback_provider = provider_id_for(rule.fallback)
        fallback_spec = specs.get(fallback_provider)
        fallback_module = (
            fallback_spec.module
            if fallback_spec is not None
            else module_for_provider(rule.fallback)
        )
        if fallback_provider != primary_provider:
            offers.append(
                ProviderOffer(
                    provider=fallback_provider,
                    module=fallback_module,
                    upstream_model=upstream_model,
                    input_price_per_1k=rule.input_price_per_1k,
                    output_price_per_1k=rule.output_price_per_1k,
                    first_party=(
                        fallback_spec.first_party
                        if fallback_spec is not None and fallback_spec.first_party is not None
                        else fallback_provider == namespace
                    ),
                    retiring_at=fallback_spec.retiring_at if fallback_spec else None,
                    enabled=fallback_spec.enabled if fallback_spec else True,
                    requires_key=fallback_spec.requires_key if fallback_spec else False,
                    api_key_field=fallback_spec.api_key_field if fallback_spec else None,
                    base_url_field=fallback_spec.base_url_field if fallback_spec else None,
                    api_key_env=fallback_spec.api_key_env if fallback_spec else None,
                )
            )
            order.append(fallback_provider)
    route = ModelRoute(
        dialect="openai",
        providers=tuple(offers),
        provider_order_override=tuple(order),
        max_output_tokens=rule.max_output_tokens,
        input_price_per_1k=rule.input_price_per_1k,
        output_price_per_1k=rule.output_price_per_1k,
    )
    aliases = (model_name,) if model_name != canonical_id else ()
    return ModelEntry(
        id=canonical_id,
        aliases=aliases,
        enabled=True,
        listed=True,
        trust=TRUST_REVIEWED,
        custom=False,
        routes={"openai": route},
        source="legacy",
        legacy_rule=rule,
    )


def build_catalogue(settings: Settings | None = None) -> Catalogue:
    """Build a catalogue snapshot from current settings."""
    settings = settings or get_settings()
    specs = _provider_specs(settings)
    entries_by_id: dict[str, ModelEntry] = {}
    alias_owner: dict[str, str] = {}

    def remove_alias_conflicts(aliases: tuple[str, ...], keep_id: str) -> None:
        for alias in aliases:
            owner = alias_owner.get(alias)
            if owner is not None and owner != keep_id:
                entries_by_id.pop(owner, None)
                for key in list(alias_owner):
                    if alias_owner.get(key) == owner:
                        alias_owner.pop(key, None)

    def add_entry(entry: ModelEntry, *, replace_aliases: bool = True) -> None:
        if entry.id in entries_by_id and entries_by_id[entry.id].id != entry.id:
            raise ValueError(f"duplicate model id: {entry.id}")
        if entry.id in alias_owner and alias_owner[entry.id] != entry.id:
            raise ValueError(f"model id conflicts with existing alias: {entry.id}")
        for alias in entry.aliases:
            owner = alias_owner.get(alias)
            if owner is not None and owner != entry.id:
                if not replace_aliases:
                    raise ValueError(f"duplicate model alias: {alias}")
                remove_alias_conflicts((alias,), entry.id)
            if alias in entries_by_id and alias != entry.id:
                if not replace_aliases:
                    raise ValueError(f"model alias conflicts with existing id: {alias}")
                entries_by_id.pop(alias, None)
        entries_by_id[entry.id] = entry
        alias_owner[entry.id] = entry.id
        for alias in entry.aliases:
            alias_owner[alias] = entry.id

    explicit_config = bool(settings.routes or settings.models)
    if not explicit_config:
        for raw in _builtin_models():
            add_entry(_parse_model_entry(raw, specs, source="builtin"), replace_aliases=False)

    for rule in settings.routes:
        entry = _legacy_entry(rule, specs)
        # Legacy rules override a built-in or earlier rule with the same
        # legacy name; otherwise duplicate rules are a configuration error.
        existing = next(
            (
                item
                for item in entries_by_id.values()
                if item.id == entry.id or rule.model in item.all_ids
            ),
            None,
        )
        if existing is not None:
            entries_by_id.pop(existing.id, None)
            for key in list(alias_owner):
                if alias_owner.get(key) == existing.id:
                    alias_owner.pop(key, None)
        else:
            if entry.id in entries_by_id or any(a in alias_owner for a in entry.aliases):
                raise ValueError(f"duplicate model route: {rule.model}")
        entries_by_id[entry.id] = entry
        alias_owner[entry.id] = entry.id
        for alias in entry.aliases:
            alias_owner[alias] = entry.id

    for raw in settings.models:
        if not isinstance(raw, dict):
            raise ValueError("MODELS_JSON entries must be objects")
        if (
            raw.get("type") == "router"
            or raw.get("router") is True
            or ("strategy" in raw and "members" in raw and "routes" not in raw)
        ):
            # Router model IDs are loaded by opengateway.routers; they are
            # synthetic IDs, not concrete model routes.
            continue
        entry = _parse_model_entry(raw, specs)
        alias_of = raw.get("alias_of")
        if alias_of is not None:
            target = entries_by_id.get(str(alias_of)) or entries_by_id.get(
                alias_owner.get(str(alias_of), "")
            )
            if target is None:
                for builtin_raw in _builtin_models():
                    builtin = _parse_model_entry(builtin_raw, specs, source="builtin")
                    if str(alias_of) in builtin.all_ids:
                        target = builtin
                        break
            if target is None:
                raise ValueError(f"alias {entry.id} references unknown model {alias_of!r}")
            if not entry.routes:
                copied_routes: dict[str, ModelRoute] = {}
                for dialect_name, target_route in target.routes.items():
                    copied_routes[dialect_name] = ModelRoute(
                        dialect=target_route.dialect,
                        providers=target_route.providers,
                        provider_order_override=target_route.provider_order_override,
                        context_window=target_route.context_window,
                        max_output_tokens=target_route.max_output_tokens,
                        input_price_per_1k=target_route.input_price_per_1k,
                        output_price_per_1k=target_route.output_price_per_1k,
                    )
                entry = ModelEntry(
                    id=entry.id,
                    aliases=entry.aliases,
                    enabled=entry.enabled,
                    listed=entry.listed,
                    trust=entry.trust,
                    custom=entry.custom,
                    routes=copied_routes,
                    source="alias",
                    legacy_rule=target.legacy_rule,
                )
        # MODELS_JSON may override an existing entry with the same id, but a
        # duplicate alias belonging to another model is a conflict.
        existing = entries_by_id.get(entry.id)
        if existing is not None:
            for key in list(alias_owner):
                if alias_owner.get(key) == existing.id:
                    alias_owner.pop(key, None)
        for alias in entry.aliases:
            owner = alias_owner.get(alias)
            if (
                owner is not None
                and owner != entry.id
                and owner != (existing.id if existing else "")
            ):
                raise ValueError(f"duplicate model alias: {alias}")
            if (
                alias in entries_by_id
                and alias != entry.id
                and (existing is None or alias != existing.id)
            ):
                raise ValueError(f"model alias conflicts with existing id: {alias}")
        entries_by_id[entry.id] = entry
        alias_owner[entry.id] = entry.id
        for alias in entry.aliases:
            alias_owner[alias] = entry.id

    entries = tuple(sorted(entries_by_id.values(), key=lambda item: item.id))
    by_id = {entry.id: entry for entry in entries}
    alias_to_id: dict[str, str] = {}
    for entry in entries:
        for alias in entry.aliases:
            if alias in by_id and alias != entry.id:
                raise ValueError(f"model alias conflicts with model id: {alias}")
            if alias in alias_to_id and alias_to_id[alias] != entry.id:
                raise ValueError(f"duplicate model alias: {alias}")
            alias_to_id[alias] = entry.id
    return Catalogue(
        entries=entries,
        by_id=by_id,
        alias_to_id=alias_to_id,
        providers=specs,
    )


_CATALOGUE_CACHE_LOCK = threading.Lock()
_CATALOGUE_CACHE: dict[tuple[int, int], tuple[Settings, Catalogue]] = {}
_CATALOGUE_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def catalogue_cache_info() -> dict[str, int]:
    with _CATALOGUE_CACHE_LOCK:
        return {
            "entries": len(_CATALOGUE_CACHE),
            "hits": _CATALOGUE_CACHE_STATS["hits"],
            "misses": _CATALOGUE_CACHE_STATS["misses"],
        }


def reset_catalogue_cache() -> None:
    with _CATALOGUE_CACHE_LOCK:
        _CATALOGUE_CACHE.clear()
        _CATALOGUE_CACHE_STATS["hits"] = 0
        _CATALOGUE_CACHE_STATS["misses"] = 0


def get_catalogue(settings: Settings | None = None) -> Catalogue:
    """Return a process-cached catalogue snapshot for ``settings``.

    Cache entries are keyed by the settings object identity and the global
    hot-path generation, which is bumped by ``invalidate_hotpath_caches`` on
    config reload and control-plane mutations. A strong reference to the
    settings snapshot prevents identity reuse across ``get_settings`` clears.
    """
    settings = settings or get_settings()
    key = (id(settings), hotpath_generation())
    with _CATALOGUE_CACHE_LOCK:
        cached = _CATALOGUE_CACHE.get(key)
        if cached is not None and cached[0] is settings:
            _CATALOGUE_CACHE_STATS["hits"] += 1
            return cached[1]
    catalogue = build_catalogue(settings)
    with _CATALOGUE_CACHE_LOCK:
        if len(_CATALOGUE_CACHE) >= 16:
            _CATALOGUE_CACHE.clear()
        _CATALOGUE_CACHE[key] = (settings, catalogue)
        _CATALOGUE_CACHE_STATS["misses"] += 1
    return catalogue


# ── Request controls ─────────────────────────────────────────────────────────


def _parse_provider_list(
    header_name: str, value: str | None, known_ids: set[str], *, allow_duplicates: bool
) -> tuple[str, ...] | None:
    if value is None or value == "":
        return None
    tokens = [part.strip() for part in value.split(",")]
    if not tokens or any(not token for token in tokens):
        raise InvalidRequestError(f"malformed {header_name} header")
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if not PROVIDER_ID_RE.fullmatch(token):
            raise InvalidRequestError(f"malformed {header_name} header")
        if token not in known_ids:
            raise InvalidRequestError(f"unknown provider in {header_name} header: {token}")
        if token in seen and not allow_duplicates:
            raise InvalidRequestError(f"duplicate provider in {header_name} header: {token}")
        if token not in seen:
            result.append(token)
            seen.add(token)
    return tuple(result)


def parse_provider_controls(
    provider_header: str | None,
    provider_order_header: str | None,
    *,
    catalogue: Catalogue | None = None,
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None]:
    """Validate ``x-og-provider`` and ``x-og-provider-order`` headers."""
    catalogue = catalogue or get_catalogue()
    known_ids = catalogue.provider_ids()
    allow = _parse_provider_list(
        "x-og-provider", provider_header, known_ids, allow_duplicates=False
    )
    preference = _parse_provider_list(
        "x-og-provider-order", provider_order_header, known_ids, allow_duplicates=False
    )
    return allow, preference


def _apply_preference(
    offers: tuple[ProviderOffer, ...], preference: tuple[str, ...] | None
) -> tuple[ProviderOffer, ...]:
    if not preference:
        return offers
    positions = {provider: index for index, provider in enumerate(preference)}
    indexed = list(enumerate(offers))
    indexed.sort(
        key=lambda pair: (
            positions.get(pair[1].provider, len(positions)),
            pair[0],
        )
    )
    return tuple(offer for _, offer in indexed)


# ── Request resolution ───────────────────────────────────────────────────────


def _synthetic_offer(
    provider: str,
    module: str,
    upstream_model: str,
    specs: Mapping[str, ProviderSpec],
) -> ProviderOffer:
    spec = specs.get(provider)
    namespace = provider
    return ProviderOffer(
        provider=provider,
        module=module,
        upstream_model=upstream_model,
        input_price_per_1k=None,
        output_price_per_1k=None,
        first_party=(
            spec.first_party
            if spec is not None and spec.first_party is not None
            else provider == namespace
        ),
        retiring_at=spec.retiring_at if spec else None,
        enabled=spec.enabled if spec else True,
        requires_key=spec.requires_key if spec else False,
        api_key_field=spec.api_key_field if spec else None,
        base_url_field=spec.base_url_field if spec else None,
        api_key_env=spec.api_key_env if spec else None,
    )


def _resolve_synthetic(
    requested: str,
    *,
    default_module: str,
    catalogue: Catalogue,
) -> tuple[ProviderOffer, str]:
    specs = catalogue.providers
    if default_module:
        provider = provider_id_for(default_module)
        module = default_module
        if "/" in requested:
            namespace, suffix = requested.split("/", 1)
            upstream = suffix if namespace == provider else requested
        else:
            upstream = requested
        return _synthetic_offer(provider, module, upstream, specs), (
            requested
            if "/" in requested and requested.split("/", 1)[0] == provider
            else f"{provider}/{requested}"
        )
    if "/" in requested:
        namespace, suffix = requested.split("/", 1)
        spec = specs.get(namespace)
        module = spec.module if spec else PREFIX_TO_MODULE.get(f"{namespace}/", "")
        if module:
            return _synthetic_offer(namespace, module, suffix, specs), requested
    module = prefix_to_module(requested)
    if module:
        provider = provider_id_for(module)
        return _synthetic_offer(provider, module, requested, specs), f"{provider}/{requested}"
    raise ModelNotFoundError(f"Unknown model: {requested}")


def _route_for_dialect(entry: ModelEntry, dialect: str) -> ModelRoute | None:
    """Return the route serving ``dialect``, falling back to the legacy openai route.

    Entries created before the extra dialects shipped (and legacy
    ``ROUTES_JSON`` rules) only declare an ``openai`` route. Requests in
    another dialect can still be translated onto that provider route;
    explicit per-dialect routes win when present.
    """
    route = entry.routes.get(dialect)
    if route is not None:
        return route
    if dialect == "responses":
        for name in ("openai_responses", "responses"):
            route = entry.routes.get(name)
            if route is not None:
                return route
    if dialect != "openai":
        return entry.routes.get("openai")
    return None


def _resolve_router_model(
    requested: str,
    *,
    dialect: str,
    settings: Settings,
    catalogue: Catalogue,
    provider_allow: tuple[str, ...] | None,
    provider_order: tuple[str, ...] | None,
    request_body: Mapping[str, Any] | None,
    key_models: list[str] | None,
) -> ResolvedModel | None:
    from opengateway.routers import evaluate_router, lookup_router

    router = lookup_router(requested, settings=settings)
    if router is None:
        return None
    if not router.enabled:
        raise ModelNotFoundError(f"Router disabled: {requested}")
    evaluation = evaluate_router(
        router.id,
        dialect=dialect,
        settings=settings,
        catalogue=catalogue,
        request_body=request_body,
        provider_allow=provider_allow,
        provider_order=provider_order,
        key_models=key_models,
    )
    if not evaluation.ranked:
        raise ModelNotFoundError(f"No qualifying member for router: {requested}")

    offers: list[ProviderOffer] = []
    seen: set[tuple[str, str, str]] = set()
    for member in evaluation.ranked:
        for offer in member.offers:
            key = (offer.provider, offer.module, offer.upstream_model)
            if key in seen:
                continue
            seen.add(key)
            offers.append(offer)
    if not offers:
        raise ModelNotFoundError(f"No qualifying member for router: {requested}")

    selected = evaluation.ranked[0]
    selected_route = _route_for_dialect(selected.entry, dialect)
    first_offer = selected.representative_offer
    input_price = (
        selected_route.input_price_per_1k
        if selected_route is not None and selected_route.input_price_per_1k is not None
        else first_offer.input_price_per_1k
    )
    output_price = (
        selected_route.output_price_per_1k
        if selected_route is not None and selected_route.output_price_per_1k is not None
        else first_offer.output_price_per_1k
    )
    route = ModelRoute(
        dialect=dialect,
        providers=tuple(offers),
        context_window=selected_route.context_window if selected_route is not None else None,
        max_output_tokens=(
            selected_route.max_output_tokens if selected_route is not None else None
        ),
        input_price_per_1k=input_price,
        output_price_per_1k=output_price,
    )
    member_aliases: list[str] = list(router.aliases)
    for member in evaluation.ranked:
        for identifier in member.entry.all_ids:
            if identifier != router.id and identifier not in member_aliases:
                member_aliases.append(identifier)
    synthetic_entry = ModelEntry(
        id=router.id,
        aliases=tuple(member_aliases),
        enabled=True,
        listed=router.listed,
        trust=(
            TRUST_UNREVIEWED
            if any(member.entry.trust == TRUST_UNREVIEWED for member in evaluation.ranked)
            else TRUST_REVIEWED
        ),
        custom=False,
        routes={},
        source="router",
        legacy_rule=None,
    )
    provider_order_ids = tuple(offer.provider for offer in offers)
    return ResolvedModel(
        requested=requested,
        canonical_id=router.id,
        dialect=dialect,
        entry=synthetic_entry,
        route=route,
        offers=tuple(offers),
        all_offers=tuple(offers),
        provider_order=provider_order_ids,
        provider_order_override=None,
        trust=synthetic_entry.trust,
        selected_model=selected.entry.id,
    )


def workspace_policy_for(workspace_id: str | None) -> dict[str, Any] | None:
    """Return the stored workspace policy for dispatch, or ``None``."""
    if not workspace_id:
        return None
    try:
        from opengateway.control_plane.service import get_control_plane_service

        info = get_control_plane_service().effective_workspace_policy(workspace_id)
    except Exception:
        return None
    return info


def resolve_model(
    requested: str,
    *,
    dialect: str = "openai",
    provider_allow: tuple[str, ...] | None = None,
    provider_order: tuple[str, ...] | None = None,
    default_module: str = "",
    catalogue: Catalogue | None = None,
    settings: Settings | None = None,
    for_request_id: bool = True,
    request_body: Mapping[str, Any] | None = None,
    key_models: list[str] | None = None,
    workspace_id: str | None = None,
) -> ResolvedModel:
    """Resolve a caller model ID to ordered provider attempts for a dialect."""
    settings = settings or get_settings()
    catalogue = catalogue or get_catalogue(settings)
    workspace_info = workspace_policy_for(workspace_id)
    if workspace_info is not None:
        workspace_providers = (workspace_info.get("policy") or {}).get("provider_allowlist")
        if workspace_providers is not None:
            if provider_allow is not None:
                provider_allow = tuple(
                    item for item in provider_allow if item in set(workspace_providers)
                )
            else:
                provider_allow = tuple(workspace_providers)
    if not isinstance(requested, str) or not requested:
        raise ModelNotFoundError("Unknown model: ")
    router_resolved = _resolve_router_model(
        requested,
        dialect=dialect,
        settings=settings,
        catalogue=catalogue,
        provider_allow=provider_allow,
        provider_order=provider_order,
        request_body=request_body,
        key_models=key_models,
    )
    if router_resolved is not None:
        return router_resolved
    entry = catalogue.find(requested)
    if entry is not None and entry.source == "builtin" and default_module:
        entry = None
    if entry is not None:
        if not entry.enabled:
            raise ModelNotFoundError(f"Model disabled: {requested}")
        route = _route_for_dialect(entry, dialect)
        if route is None:
            raise ModelNotFoundError(f"Unknown model: {requested}")
        all_ordered, override = order_route_offers(entry, route, route.dialect)
        active = tuple(offer for offer in all_ordered if offer.enabled)
        if provider_allow is not None:
            allowed_all = [offer for offer in all_ordered if offer.provider in provider_allow]
            available = [offer.provider for offer in active] or [
                offer.provider for offer in all_ordered
            ]
            if not allowed_all:
                raise ProviderNotServedError(
                    f"provider not served for model {requested}: "
                    f"requested {','.join(provider_allow)}; available providers: {','.join(available)}",
                    available_providers=available,
                )
            allowed_active = [offer for offer in active if offer.provider in provider_allow]
            if not allowed_active:
                raise ProviderNotServedError(
                    f"provider not served for model {requested}: "
                    f"requested {','.join(provider_allow)}; available providers: {','.join(available)}",
                    available_providers=available,
                )
            active = tuple(allowed_active)
        active = _apply_preference(active, provider_order)
        if not active:
            raise GatewayError(
                f"all providers are off for model {requested}",
                code="provider_unavailable",
            )
        provider_order_ids = tuple(offer.provider for offer in active)
        return ResolvedModel(
            requested=requested,
            canonical_id=entry.id,
            dialect=dialect,
            entry=entry,
            route=route,
            offers=active,
            all_offers=all_ordered,
            provider_order=provider_order_ids,
            provider_order_override=override,
            trust=entry.trust,
        )

    offer, canonical_id = _resolve_synthetic(
        requested, default_module=default_module, catalogue=catalogue
    )
    if not offer.enabled:
        raise GatewayError(
            f"all providers are off for model {requested}", code="provider_unavailable"
        )
    if provider_allow is not None and offer.provider not in provider_allow:
        raise ProviderNotServedError(
            f"provider not served for model {requested}: "
            f"requested {','.join(provider_allow)}; available providers: {offer.provider}",
            available_providers=[offer.provider],
        )
    active = (offer,)
    provider_order_ids = (offer.provider,)
    return ResolvedModel(
        requested=requested,
        canonical_id=canonical_id,
        dialect=dialect,
        entry=None,
        route=None,
        offers=active,
        all_offers=active,
        provider_order=provider_order_ids,
        provider_order_override=None,
        trust=TRUST_REVIEWED,
    )


def key_can_access_model(models: list[str] | None, resolved: ResolvedModel) -> bool:
    """Intersect a key's model allow-list with canonical IDs and aliases."""
    if models is None:
        return True
    candidates = {resolved.requested, resolved.canonical_id}
    if resolved.entry is not None:
        candidates.update(resolved.entry.all_ids)
    return any(candidate in models for candidate in candidates)


def enforce_workspace_active(
    settings: Settings | None = None, *, workspace_id: str | None = None
) -> None:
    settings = settings or get_settings()
    if settings.workspace_paused:
        raise PermissionDeniedError("workspace is paused")
    if workspace_id:
        info = workspace_policy_for(workspace_id)
        status = (info or {}).get("status")
        if status in {"paused", "archived"}:
            raise PermissionDeniedError(f"workspace is {status}")


def trust_headers_for_model(model: str, *, catalogue: Catalogue | None = None) -> dict[str, str]:
    catalogue = catalogue or get_catalogue()
    entry = catalogue.find(model)
    if entry is not None and entry.trust == TRUST_UNREVIEWED:
        return {"x-og-model-trust": TRUST_UNREVIEWED}
    return {}


# ── Availability and operator testing ───────────────────────────────────────


def model_availability(
    entry: ModelEntry,
    route: ModelRoute,
    *,
    key_models: list[str] | None,
    settings: Settings,
    catalogue: Catalogue,
    workspace_id: str | None = None,
) -> str:
    """Compute the ADR-006 availability state for one model/dialect route."""
    if settings.workspace_paused:
        return "workspace_paused"
    workspace_info = workspace_policy_for(workspace_id)
    if workspace_info is not None and workspace_info.get("status") in {"paused", "archived"}:
        return "workspace_paused"
    if not key_access_for_entry(entry, key_models):
        return "restricted"
    if not entry.listed:
        return "not_listed"
    if not entry.enabled:
        return "provider_off"
    ordered, _ = order_route_offers(entry, route, route.dialect)
    active = [offer for offer in ordered if offer.enabled]
    if not active:
        return "provider_off"
    if not any(offer_key_configured(offer, settings) for offer in active):
        return "needs_provider_key"
    return "available"


def key_access_for_entry(entry: ModelEntry, models: list[str] | None) -> bool:
    if models is None:
        return True
    return any(identifier in models for identifier in entry.all_ids)


def test_custom_model(model_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """Validate a custom model before enabling it (operator test flow).

    Checks that the model exists, imports each route's provider adapter and
    verifies required provider keys are configured. Never calls the provider.
    """
    settings = settings or get_settings()
    catalogue = get_catalogue(settings)
    entry = catalogue.find(model_id)
    if entry is None:
        return {"model": model_id, "ok": False, "error": "unknown model", "providers": []}
    results: list[dict[str, Any]] = []
    ok = True
    for dialect, route in sorted(entry.routes.items()):
        for offer in route.providers:
            import_ok = True
            error: str | None = None
            try:
                from opengateway.providers.base import BaseProvider

                module = importlib.import_module(offer.module)
                import_ok = any(
                    isinstance(value, type)
                    and issubclass(value, BaseProvider)
                    and value is not BaseProvider
                    for value in vars(module).values()
                )
                if not import_ok:
                    error = f"provider module {offer.module} has no provider class"
            except ModuleNotFoundError:
                import_ok = False
                error = f"provider adapter not installed: {offer.module}"
            key_ok = offer_key_configured(offer, settings)
            provider_ok = import_ok and key_ok and offer.enabled
            if not provider_ok:
                ok = False
            results.append(
                {
                    "dialect": dialect,
                    "provider": offer.provider,
                    "module": offer.module,
                    "import_ok": import_ok,
                    "key_ok": key_ok,
                    "enabled": offer.enabled,
                    "ok": provider_ok,
                    "error": error,
                }
            )
    return {
        "model": entry.id,
        "trust": entry.trust,
        "custom": entry.custom,
        "enabled": entry.enabled,
        "ok": ok and bool(results),
        "providers": results,
    }
