"""Model discovery metadata rows and Gemini-shaped listings (ADR-006).

Pure, provider-free: every field comes from the local catalogue and
configuration. No upstream request is ever made.
"""

from __future__ import annotations

from typing import Any

from opengateway.catalogue import (
    SUPPORTED_DIALECTS,
    Catalogue,
    ModelEntry,
    ModelRoute,
    ProviderOffer,
    ResolvedModel,
    build_catalogue,
    is_retiring_soon,
    model_availability,
    offer_key_configured,
    order_route_offers,
    resolve_model,
    workspace_policy_for,
)
from opengateway.config import Settings, get_settings
from opengateway.errors import ModelNotFoundError


def _pricing_dict(input_price: float | None, output_price: float | None) -> dict[str, Any] | None:
    if input_price is None and output_price is None:
        return None
    return {"input_per_1k": input_price, "output_per_1k": output_price, "currency": "USD"}


def _provider_metadata(
    offer: ProviderOffer,
    *,
    order: int,
    settings: Settings,
) -> dict[str, Any]:
    configured = offer_key_configured(offer, settings)
    if not offer.enabled:
        availability = "provider_off"
    elif not configured:
        availability = "needs_provider_key"
    else:
        availability = "available"
    return {
        "id": offer.provider,
        "provider": offer.provider,
        "module": offer.module,
        "model": offer.upstream_model,
        "order": order,
        "eligible": offer.enabled and configured,
        "availability": availability,
        "first_party": offer.first_party,
        "retiring_at": offer.retiring_at.isoformat() if offer.retiring_at else None,
        "retiring_soon": is_retiring_soon(offer),
        "pricing": _pricing_dict(offer.input_price_per_1k, offer.output_price_per_1k),
    }


def _entry_row(
    entry: ModelEntry,
    route: ModelRoute,
    *,
    key_models: list[str] | None,
    settings: Settings,
    catalogue: Catalogue,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    availability = model_availability(
        entry,
        route,
        key_models=key_models,
        settings=settings,
        catalogue=catalogue,
        workspace_id=workspace_id,
    )
    ordered, override = order_route_offers(entry, route, route.dialect)
    providers = [
        _provider_metadata(offer, order=index + 1, settings=settings)
        for index, offer in enumerate(ordered)
    ]
    pricing = _pricing_dict(route.input_price_per_1k, route.output_price_per_1k)
    if pricing is None and ordered:
        first = ordered[0]
        pricing = _pricing_dict(first.input_price_per_1k, first.output_price_per_1k)
    return {
        "id": entry.id,
        "object": "model",
        "owned_by": entry.id.split("/", 1)[0],
        "dialect": route.dialect,
        "model_id": entry.id,
        "enabled": entry.enabled,
        "listed": entry.listed,
        "trust": entry.trust,
        "custom": entry.custom,
        "availability": availability,
        "aliases": list(entry.aliases),
        "context_window": route.context_window,
        "max_output_tokens": route.max_output_tokens,
        "pricing": pricing,
        "providers": providers,
        "provider_order": [offer.provider for offer in ordered],
        "provider_order_override": list(override) if override is not None else None,
    }


def _router_row(
    router: Any,
    *,
    dialect: str,
    key_models: list[str] | None,
    settings: Settings,
    catalogue: Catalogue,
) -> dict[str, Any]:
    from opengateway.routers import evaluate_router

    evaluation = evaluate_router(
        router.id,
        dialect=dialect,
        settings=settings,
        catalogue=catalogue,
        key_models=key_models,
    )
    router_allowed = (
        key_models is None
        or router.id in key_models
        or any(alias in key_models for alias in router.aliases)
    )
    any_ranked = bool(evaluation.ranked)
    restricted = (
        not any_ranked
        and router.enabled
        and not router_allowed
        and any(
            reason.get("code") == "key_not_allowed"
            for member in evaluation.excluded
            for reason in member.reasons
        )
    )

    if settings.workspace_paused:
        availability = "workspace_paused"
    elif restricted:
        availability = "restricted"
    elif not router.listed:
        availability = "not_listed"
    elif not router.enabled:
        availability = "provider_off"
    elif any_ranked:
        availability = "available"
    else:
        reason_codes = {
            reason.get("code") for member in evaluation.excluded for reason in member.reasons
        }
        availability = (
            "needs_provider_key"
            if reason_codes and reason_codes <= {"needs_provider_key", "provider_off"}
            else "provider_off"
        )

    providers: list[dict[str, Any]] = []
    order = 0
    provider_order: list[str] = []
    for member in evaluation.ranked:
        for offer in member.offers:
            order += 1
            if offer.provider not in provider_order:
                provider_order.append(offer.provider)
            providers.append(
                {
                    "id": offer.provider,
                    "provider": offer.provider,
                    "module": offer.module,
                    "model": offer.upstream_model,
                    "router_model": member.entry.id,
                    "order": order,
                    "eligible": True,
                    "availability": "available",
                    "first_party": offer.first_party,
                    "retiring_at": offer.retiring_at.isoformat() if offer.retiring_at else None,
                    "retiring_soon": is_retiring_soon(offer),
                    "pricing": _pricing_dict(offer.input_price_per_1k, offer.output_price_per_1k),
                }
            )

    selected = evaluation.ranked[0] if evaluation.ranked else None
    selected_offer = selected.representative_offer if selected is not None else None
    selected_route = selected.entry.routes.get(dialect) if selected is not None else None
    pricing = (
        _pricing_dict(selected_offer.input_price_per_1k, selected_offer.output_price_per_1k)
        if selected_offer is not None
        else None
    )
    if pricing is None and selected_route is not None:
        pricing = _pricing_dict(
            selected_route.input_price_per_1k,
            selected_route.output_price_per_1k,
        )
    return {
        "id": router.id,
        "object": "model",
        "owned_by": router.id.split("/", 1)[0],
        "dialect": dialect,
        "model_id": router.id,
        "enabled": router.enabled,
        "listed": router.listed,
        "trust": (
            "unreviewed"
            if any(member.entry.trust == "unreviewed" for member in evaluation.ranked)
            else "reviewed"
        ),
        "custom": False,
        "router": True,
        "availability": availability,
        "aliases": list(router.aliases),
        "context_window": selected_route.context_window if selected_route is not None else None,
        "max_output_tokens": (
            selected_route.max_output_tokens if selected_route is not None else None
        ),
        "pricing": pricing,
        "providers": providers,
        "provider_order": provider_order,
        "provider_order_override": None,
        "strategy": {
            "id": router.strategy.id,
            "type": router.strategy.kind,
            "schema": router.strategy.schema_version,
            "digest": router.strategy.digest,
            "metric_versions": dict(router.strategy.metric_versions),
        },
        "strategy_digest": router.strategy.digest,
        "evidence_digest": evaluation.evidence_digest,
        "members": [member.entry.id for member in evaluation.ranked],
        "excluded": [member.to_dict() for member in evaluation.excluded],
    }


def _synthetic_row(
    resolved: ResolvedModel,
    *,
    key_models: list[str] | None,
    settings: Settings,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    offer = resolved.offers[0]
    configured = offer_key_configured(offer, settings)
    workspace_info = workspace_policy_for(workspace_id)
    if settings.workspace_paused or (
        workspace_info is not None and workspace_info.get("status") in {"paused", "archived"}
    ):
        availability = "workspace_paused"
    elif not offer.enabled:
        availability = "provider_off"
    elif not configured:
        availability = "needs_provider_key"
    elif key_models is not None and resolved.requested not in key_models:
        availability = "restricted"
    else:
        availability = "available"
    providers = [_provider_metadata(offer, order=1, settings=settings)]
    return {
        "id": resolved.canonical_id,
        "object": "model",
        "owned_by": offer.provider,
        "dialect": resolved.dialect,
        "model_id": resolved.canonical_id,
        "enabled": True,
        "listed": True,
        "trust": resolved.trust,
        "custom": False,
        "availability": availability,
        "aliases": [resolved.requested] if resolved.requested != resolved.canonical_id else [],
        "context_window": None,
        "max_output_tokens": None,
        "pricing": None,
        "providers": providers,
        "provider_order": [offer.provider],
        "provider_order_override": None,
    }


def list_model_rows(
    *,
    key_models: list[str] | None,
    include_unavailable: bool = False,
    dialect: str | None = None,
    settings: Settings | None = None,
    catalogue: Catalogue | None = None,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Rows the calling key can call, once per serving dialect."""
    settings = settings or get_settings()
    catalogue = catalogue or build_catalogue(settings)
    dialects = (dialect,) if dialect else SUPPORTED_DIALECTS
    rows: list[dict[str, Any]] = []
    for entry in catalogue.entries:
        for dialect_name in dialects:
            route = entry.routes.get(dialect_name)
            if route is None:
                continue
            row = _entry_row(
                entry,
                route,
                key_models=key_models,
                settings=settings,
                catalogue=catalogue,
                workspace_id=workspace_id,
            )
            if include_unavailable or row["availability"] == "available":
                rows.append(row)
    from opengateway.routers import load_router_definitions

    for router in load_router_definitions(settings).values():
        for dialect_name in dialects:
            row = _router_row(
                router,
                dialect=dialect_name,
                key_models=key_models,
                settings=settings,
                catalogue=catalogue,
            )
            if include_unavailable or row["availability"] == "available":
                rows.append(row)
    rows.sort(key=lambda row: (str(row["id"]), str(row["dialect"])))
    return rows


def get_model_row(
    model: str,
    *,
    key_models: list[str] | None,
    settings: Settings | None = None,
    catalogue: Catalogue | None = None,
    dialect: str = "openai",
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Single-model lookup with route and provider metadata."""
    settings = settings or get_settings()
    catalogue = catalogue or build_catalogue(settings)
    from opengateway.routers import lookup_router

    router = lookup_router(model, settings=settings)
    if router is not None:
        row = _router_row(
            router,
            dialect=dialect,
            key_models=key_models,
            settings=settings,
            catalogue=catalogue,
        )
        if router.enabled and not row["members"] and row["availability"] != "workspace_paused":
            raise ModelNotFoundError(f"No qualifying member for router: {model}")
        if model != row["id"]:
            row["requested_id"] = model
        return row
    entry = catalogue.find(model)
    if entry is not None:
        route = entry.routes.get(dialect)
        if route is None:
            raise ModelNotFoundError(f"Unknown model: {model}")
        row = _entry_row(
            entry,
            route,
            key_models=key_models,
            settings=settings,
            catalogue=catalogue,
            workspace_id=workspace_id,
        )
        if model != entry.id:
            row["requested_id"] = model
        return row
    try:
        resolved = resolve_model(
            model,
            dialect=dialect,
            catalogue=catalogue,
            settings=settings,
            workspace_id=workspace_id,
        )
    except ModelNotFoundError:
        raise
    row = _synthetic_row(
        resolved, key_models=key_models, settings=settings, workspace_id=workspace_id
    )
    if model != row["id"]:
        row["requested_id"] = model
    return row


def openai_list_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"object": "list", "data": rows}


def gemini_model_payload(row: dict[str, Any]) -> dict[str, Any]:
    model_id = str(row["id"])
    context_window = row.get("context_window")
    max_output = row.get("max_output_tokens")
    payload: dict[str, Any] = {
        "name": f"models/{model_id}",
        "displayName": model_id.split("/", 1)[-1],
        "description": f"{row['dialect']} model ({row['availability']})",
        "supportedGenerationMethods": ["generateContent"],
        "dialect": row["dialect"],
        "providers": row["providers"],
        "providerOrder": row["provider_order"],
        "provider_order_override": row["provider_order_override"],
        "pricing": row["pricing"],
        "availability": row["availability"],
        "enabled": row["enabled"],
        "listed": row["listed"],
        "trust": row["trust"],
    }
    if context_window is not None:
        payload["inputTokenLimit"] = context_window
    if max_output is not None:
        payload["outputTokenLimit"] = max_output
    return payload


def gemini_list_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"models": [gemini_model_payload(row) for row in rows]}


def list_models_payload(rows: list[dict[str, Any]], *, gemini_shape: bool) -> dict[str, Any]:
    if gemini_shape:
        return gemini_list_payload(rows)
    return openai_list_payload(rows)


def get_model_payload(row: dict[str, Any], *, gemini_shape: bool) -> dict[str, Any]:
    if gemini_shape:
        return gemini_model_payload(row)
    return row
