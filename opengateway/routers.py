"""Synthetic router model IDs, built-ins and ranking explanations (ADR-007).

Routers select among member model IDs using a built-in or custom strategy.
They cannot contain other routers. Built-in routers live under the reserved
``og/`` prefix and may be hidden or disabled but not edited.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from opengateway.capabilities import ModelCapabilities, capabilities_for
from opengateway.errors import InvalidRequestError, InvalidStrategyError, ModelNotFoundError
from opengateway.failover import context_window_allows, is_self_contained_text_request
from opengateway.fidelity import (
    FILE_PART_TYPES,
    IMAGE_PART_TYPES,
    REASONING_FIELDS,
    TOOLS_FIELDS,
    WEB_SEARCH_FIELDS,
    WEB_SEARCH_TOOL_TYPES,
)
from opengateway.hotpath import hotpath_generation, invalidate_hotpath_caches
from opengateway.strategies import (
    DEFAULT_METRIC_VERSIONS,
    StrategyDefinition,
    builtin_strategies,
    canonical_json,
    evaluate_member,
    sha256_hex,
    strategy_metric_version,
    validate_strategy,
)

if TYPE_CHECKING:
    from opengateway.catalogue import (
        Catalogue,
        ModelEntry,
        ProviderOffer,
    )
    from opengateway.config import Settings

RESERVED_ROUTER_PREFIX = "og/"
BUILTIN_ROUTER_IDS = (
    "og/most-intelligent",
    "og/cheapest",
    "og/fastest",
    "og/cost-constrained",
    "og/most-intelligent-cheap",
    "og/fastest-cheap",
)
_BUILTIN_ROUTER_ALIASES = {
    "og/most-intelligent": ("og/quality-first",),
    "og/cost-constrained": ("og/best-value",),
    "og/most-intelligent-cheap": ("og/best-value",),
}

_RUNTIME_ROUTER_SPECS: dict[str, dict[str, Any]] = {}
_RUNTIME_STRATEGY_SPECS: dict[str, dict[str, Any]] = {}
_DELETED_ROUTERS: set[str] = set()
_DELETED_STRATEGIES: set[str] = set()
_BUILTIN_STATE: dict[str, dict[str, bool]] = {}

_DEFINITIONS_CACHE_LOCK = threading.Lock()
_STRATEGY_DEFINITIONS_CACHE: dict[tuple[int, int], tuple[Any, dict[str, StrategyDefinition]]] = {}
_ROUTER_DEFINITIONS_CACHE: dict[tuple[int, int], tuple[Any, dict[str, RouterDefinition]]] = {}
_DEFINITIONS_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def router_cache_info() -> dict[str, int]:
    with _DEFINITIONS_CACHE_LOCK:
        return {
            "strategy_entries": len(_STRATEGY_DEFINITIONS_CACHE),
            "router_entries": len(_ROUTER_DEFINITIONS_CACHE),
            "hits": _DEFINITIONS_CACHE_STATS["hits"],
            "misses": _DEFINITIONS_CACHE_STATS["misses"],
        }


def reset_router_cache() -> None:
    with _DEFINITIONS_CACHE_LOCK:
        _STRATEGY_DEFINITIONS_CACHE.clear()
        _ROUTER_DEFINITIONS_CACHE.clear()
        _DEFINITIONS_CACHE_STATS["hits"] = 0
        _DEFINITIONS_CACHE_STATS["misses"] = 0


def clear_routing_state() -> None:
    """Clear all in-process router/strategy control-plane state (used by tests)."""
    _RUNTIME_ROUTER_SPECS.clear()
    _RUNTIME_STRATEGY_SPECS.clear()
    _DELETED_ROUTERS.clear()
    _DELETED_STRATEGIES.clear()
    _BUILTIN_STATE.clear()
    invalidate_hotpath_caches()


@dataclass(frozen=True, slots=True)
class RouterDefinition:
    id: str
    strategy: StrategyDefinition
    members: tuple[str, ...] | None
    enabled: bool = True
    listed: bool = True
    aliases: tuple[str, ...] = ()
    description: str | None = None
    builtin: bool = False
    source: str = "config"

    @property
    def strategy_id(self) -> str:
        return self.strategy.id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "strategy": self.strategy.id,
            "strategy_type": self.strategy.kind,
            "strategy_digest": self.strategy.digest,
            "schema": self.strategy.schema_version,
            "metric_versions": dict(self.strategy.metric_versions),
            "members": list(self.members) if self.members is not None else None,
            "enabled": self.enabled,
            "listed": self.listed,
            "aliases": list(self.aliases),
            "description": self.description,
            "builtin": self.builtin,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class BenchmarkEntry:
    model: str
    provider: str | None = None
    dialect: str | None = None
    reasoning_effort: str | None = None
    intelligence: float | None = None
    time_per_task: float | None = None
    cost_per_task: float | None = None
    metric_versions: Mapping[str, str] = field(default_factory=dict)
    source: str | None = None
    updated_at: str | None = None


@dataclass(slots=True)
class RankedMember:
    entry: ModelEntry
    offers: tuple[ProviderOffer, ...]
    representative_offer: ProviderOffer
    facts: dict[str, float | None]
    evidence: list[dict[str, Any]]
    metric_versions: dict[str, str]
    sort_values: tuple[float, ...]

    def to_dict(self, *, rank: int) -> dict[str, Any]:
        return {
            "rank": rank,
            "model": self.entry.id,
            "provider": self.representative_offer.provider,
            "selected": rank == 1,
            "facts": dict(self.facts),
            "metric_versions": dict(self.metric_versions),
            "evidence": list(self.evidence),
            "targets": [
                {
                    "provider": offer.provider,
                    "module": offer.module,
                    "model": offer.upstream_model,
                    "upstream_model": offer.upstream_model,
                }
                for offer in self.offers
            ],
        }


@dataclass(slots=True)
class ExcludedMember:
    model: str
    reasons: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        reason = self.reasons[0] if self.reasons else {}
        return {
            "model": self.model,
            "reasons": list(self.reasons),
            "reason": reason.get("reason"),
            "actual": reason.get("value"),
        }


@dataclass(slots=True)
class RouterEvaluation:
    router: RouterDefinition
    dialect: str
    ranked: list[RankedMember]
    excluded: list[ExcludedMember]
    metric_versions: dict[str, str]
    evidence_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "router": self.router.id,
            "dialect": self.dialect,
            "strategy": {
                "id": self.router.strategy.id,
                "type": self.router.strategy.kind,
                "schema": self.router.strategy.schema_version,
                "digest": self.router.strategy.digest,
                "metric_versions": dict(self.router.strategy.metric_versions),
            },
            "metric_versions": dict(self.metric_versions),
            "strategy_digest": self.router.strategy.digest,
            "evidence_digest": self.evidence_digest,
            "ranked": [member.to_dict(rank=index + 1) for index, member in enumerate(self.ranked)],
            "excluded": [member.to_dict() for member in self.excluded],
        }


def _parse_bool(value: Any, default: bool) -> bool:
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
    raise InvalidRequestError(f"invalid boolean in router definition: {value!r}")


def _strategy_specs(settings: Settings) -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for name, definition in builtin_strategies().items():
        specs[name] = {
            "id": name,
            "type": definition.kind,
            "schema": definition.schema_version,
            "pipeline": [step.to_dict() for step in definition.pipeline],
            "metric_versions": dict(definition.metric_versions),
            "price": {
                "input_weight": definition.input_weight,
                "output_weight": definition.output_weight,
            },
            "token_assumption": {
                "input_tokens": definition.input_tokens,
                "output_tokens": definition.output_tokens,
            },
        }
    for raw in settings.strategies:
        if not isinstance(raw, Mapping):
            raise InvalidStrategyError("STRATEGIES_JSON entries must be objects")
        spec = dict(raw)
        strategy_id = spec.get("id")
        if not isinstance(strategy_id, str) or not strategy_id:
            raise InvalidStrategyError("strategy entry needs a non-empty id")
        if strategy_id in builtin_strategies():
            raise InvalidStrategyError(f"built-in strategy cannot be replaced: {strategy_id}")
        if strategy_id in _DELETED_STRATEGIES:
            continue
        specs[strategy_id] = spec
    for strategy_id, spec in _RUNTIME_STRATEGY_SPECS.items():
        if strategy_id in _DELETED_STRATEGIES:
            continue
        specs[strategy_id] = spec
    return specs


def _load_strategy_definitions_uncached(settings: Settings) -> dict[str, StrategyDefinition]:
    definitions: dict[str, StrategyDefinition] = dict(builtin_strategies())
    for strategy_id, spec in _strategy_specs(settings).items():
        if strategy_id in definitions and definition_source(settings, strategy_id) == "builtin":
            continue
        source = "runtime" if strategy_id in _RUNTIME_STRATEGY_SPECS else "config"
        definitions[strategy_id] = validate_strategy(spec, strategy_id=strategy_id, source=source)
    return definitions


def load_strategy_definitions(settings: Settings) -> dict[str, StrategyDefinition]:
    key = (id(settings), hotpath_generation())
    with _DEFINITIONS_CACHE_LOCK:
        cached = _STRATEGY_DEFINITIONS_CACHE.get(key)
        if cached is not None and cached[0] is settings:
            _DEFINITIONS_CACHE_STATS["hits"] += 1
            return cached[1]
    definitions = _load_strategy_definitions_uncached(settings)
    with _DEFINITIONS_CACHE_LOCK:
        if len(_STRATEGY_DEFINITIONS_CACHE) >= 16:
            _STRATEGY_DEFINITIONS_CACHE.clear()
        _STRATEGY_DEFINITIONS_CACHE[key] = (settings, definitions)
        _DEFINITIONS_CACHE_STATS["misses"] += 1
    return definitions


def definition_source(settings: Settings, strategy_id: str) -> str:
    if strategy_id in builtin_strategies():
        return "builtin"
    if strategy_id in _RUNTIME_STRATEGY_SPECS:
        return "runtime"
    for raw in settings.strategies:
        if isinstance(raw, Mapping) and raw.get("id") == strategy_id:
            return "config"
    return "config"


def resolve_strategy(
    ref: Any,
    settings: Settings,
    strategies: Mapping[str, StrategyDefinition] | None = None,
) -> StrategyDefinition:
    if isinstance(ref, Mapping):
        return validate_strategy(ref, source="inline")
    if not isinstance(ref, str) or not ref:
        raise InvalidStrategyError("router strategy must be a strategy id or definition object")
    strategies = strategies or load_strategy_definitions(settings)
    definition = strategies.get(ref)
    if definition is None:
        raise InvalidStrategyError(f"unknown strategy: {ref}")
    return definition


def _builtin_router_strategy_specs(settings: Settings) -> dict[str, dict[str, Any]]:
    constraint = float(settings.routing_cost_constraint)
    return {
        "og/most-intelligent": {
            "id": "og/most-intelligent",
            "type": "highest_quality",
            "metric_versions": {"intelligence": DEFAULT_METRIC_VERSIONS["intelligence"]},
        },
        "og/cheapest": {
            "id": "og/cheapest",
            "type": "cheapest",
            "metric_versions": {"cost-per-task": DEFAULT_METRIC_VERSIONS["cost-per-task"]},
        },
        "og/fastest": {
            "id": "og/fastest",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "pipeline": [{"sort": [{"fact": "time-per-task", "order": "asc"}]}],
            "metric_versions": {"time-per-task": DEFAULT_METRIC_VERSIONS["time-per-task"]},
        },
        "og/cost-constrained": {
            "id": "og/cost-constrained",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "pipeline": [
                {
                    "filter": {
                        "fact": "cost-per-task",
                        "op": "<=",
                        "value": constraint,
                    }
                },
                {"sort": [{"fact": "intelligence", "order": "desc"}]},
            ],
            "metric_versions": {
                "intelligence": DEFAULT_METRIC_VERSIONS["intelligence"],
                "cost-per-task": DEFAULT_METRIC_VERSIONS["cost-per-task"],
            },
        },
        "og/most-intelligent-cheap": {
            "id": "og/most-intelligent-cheap",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "pipeline": [
                {
                    "filter": {
                        "fact": "cost-per-task",
                        "op": "<=",
                        "value": constraint,
                    }
                },
                {"sort": [{"fact": "intelligence", "order": "desc"}]},
            ],
            "metric_versions": {
                "intelligence": DEFAULT_METRIC_VERSIONS["intelligence"],
                "cost-per-task": DEFAULT_METRIC_VERSIONS["cost-per-task"],
            },
        },
        "og/fastest-cheap": {
            "id": "og/fastest-cheap",
            "type": "custom",
            "schema": "strategy-tree.v1",
            "pipeline": [
                {
                    "filter": {
                        "fact": "cost-per-task",
                        "op": "<=",
                        "value": constraint,
                    }
                },
                {"sort": [{"fact": "time-per-task", "order": "asc"}]},
            ],
            "metric_versions": {
                "time-per-task": DEFAULT_METRIC_VERSIONS["time-per-task"],
                "cost-per-task": DEFAULT_METRIC_VERSIONS["cost-per-task"],
            },
        },
    }


def _builtin_router_definitions(settings: Settings) -> dict[str, RouterDefinition]:
    definitions: dict[str, RouterDefinition] = {}
    strategy_specs = _builtin_router_strategy_specs(settings)
    for router_id in BUILTIN_ROUTER_IDS:
        state = _BUILTIN_STATE.get(router_id, {})
        strategy = validate_strategy(
            strategy_specs[router_id],
            strategy_id=router_id,
            source="builtin",
        )
        definitions[router_id] = RouterDefinition(
            id=router_id,
            strategy=strategy,
            members=None,
            enabled=state.get("enabled", True),
            listed=state.get("listed", True),
            aliases=_BUILTIN_ROUTER_ALIASES.get(router_id, ()),
            builtin=True,
            source="builtin",
        )
    return definitions


def _router_like_models(settings: Settings) -> list[Mapping[str, Any]]:
    result: list[Mapping[str, Any]] = []
    for raw in settings.models:
        if not isinstance(raw, Mapping):
            continue
        if (
            raw.get("type") == "router"
            or raw.get("router") is True
            or ("strategy" in raw and "members" in raw and "routes" not in raw)
        ):
            result.append(raw)
    return result


def _config_router_specs(
    settings: Settings,
) -> tuple[list[Mapping[str, Any]], dict[str, dict[str, bool]]]:
    specs: list[Mapping[str, Any]] = []
    builtin_overrides: dict[str, dict[str, bool]] = {}
    candidates: list[Any] = [*settings.routers, *_router_like_models(settings)]
    for raw in candidates:
        if not isinstance(raw, Mapping):
            raise InvalidRequestError("ROUTERS_JSON entries must be objects")
        router_id = raw.get("id")
        if not isinstance(router_id, str) or not router_id:
            raise InvalidRequestError("router entry needs a non-empty id")
        if router_id in BUILTIN_ROUTER_IDS:
            extra = set(raw) - {"id", "enabled", "listed"}
            if extra:
                raise InvalidRequestError(
                    f"built-in router {router_id} can only be hidden or disabled"
                )
            override = builtin_overrides.setdefault(router_id, {})
            if "enabled" in raw:
                override["enabled"] = _parse_bool(raw.get("enabled"), True)
            if "listed" in raw:
                override["listed"] = _parse_bool(raw.get("listed"), True)
            continue
        if router_id.startswith(RESERVED_ROUTER_PREFIX):
            raise InvalidRequestError(
                f"router id prefix {RESERVED_ROUTER_PREFIX!r} is reserved for built-in routers"
            )
        if router_id in _DELETED_ROUTERS:
            continue
        specs.append(raw)
    return specs, builtin_overrides


_ROUTER_FIELDS = frozenset(
    {
        "id",
        "type",
        "strategy",
        "strategy_id",
        "members",
        "aliases",
        "description",
        "enabled",
        "listed",
    }
)


def _model_identifiers(settings: Settings) -> set[str]:
    identifiers: set[str] = set()
    for raw in settings.models:
        if not isinstance(raw, Mapping):
            continue
        model_id = raw.get("id")
        if isinstance(model_id, str) and model_id:
            identifiers.add(model_id)
        aliases = raw.get("aliases")
        if isinstance(aliases, list):
            identifiers.update(str(alias) for alias in aliases if isinstance(alias, str) and alias)
    for rule in settings.routes:
        identifiers.add(rule.model)
    return identifiers


def _validate_router_alias_collisions(
    definitions: Mapping[str, RouterDefinition],
    settings: Settings,
) -> None:
    model_ids = _model_identifiers(settings)
    builtin_aliases = {
        alias
        for definition in definitions.values()
        if definition.builtin
        for alias in definition.aliases
    }
    seen_user_aliases: set[str] = set()
    for definition in definitions.values():
        for alias in definition.aliases:
            if definition.builtin:
                continue
            if alias.startswith(RESERVED_ROUTER_PREFIX):
                raise InvalidRequestError(
                    f"router {definition.id} alias {alias!r} uses reserved prefix"
                )
            if alias in definitions:
                raise InvalidRequestError(
                    f"router {definition.id} alias {alias!r} collides with a router id"
                )
            if alias in model_ids:
                raise InvalidRequestError(
                    f"router {definition.id} alias {alias!r} collides with a model id"
                )
            if alias in builtin_aliases or alias in seen_user_aliases:
                raise InvalidRequestError(
                    f"router {definition.id} alias {alias!r} collides with another alias"
                )
            seen_user_aliases.add(alias)


def _parse_router_spec(
    raw: Mapping[str, Any],
    *,
    settings: Settings,
    strategies: Mapping[str, StrategyDefinition],
    all_router_ids: set[str],
    source: str,
) -> RouterDefinition:
    unknown_fields = sorted(set(raw) - _ROUTER_FIELDS)
    if unknown_fields:
        raise InvalidRequestError(f"unsupported router field: {unknown_fields[0]!r}")
    router_id = raw.get("id")
    if not isinstance(router_id, str) or not router_id:
        raise InvalidRequestError("router entry needs a non-empty id")
    if router_id.startswith(RESERVED_ROUTER_PREFIX):
        raise InvalidRequestError(
            f"router id prefix {RESERVED_ROUTER_PREFIX!r} is reserved for built-in routers"
        )
    strategy_ref = raw.get("strategy", raw.get("strategy_id"))
    if strategy_ref is None:
        raise InvalidStrategyError(f"router {router_id} needs a strategy")
    strategy = resolve_strategy(strategy_ref, settings, strategies)
    raw_members = raw.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise InvalidRequestError(f"router {router_id} needs a non-empty members list")
    if any(not isinstance(member, str) or not member for member in raw_members):
        raise InvalidRequestError(f"router {router_id} members must be non-empty strings")
    members = tuple(raw_members)
    if len(set(members)) != len(members):
        raise InvalidRequestError(f"duplicate member in router {router_id}")
    for member in members:
        if member in all_router_ids or member.startswith(RESERVED_ROUTER_PREFIX):
            raise InvalidRequestError(
                f"router {router_id} member {member!r} is a router; nested routers are not allowed"
            )
    aliases_raw = raw.get("aliases", [])
    if not isinstance(aliases_raw, list) or any(
        not isinstance(alias, str) or not alias for alias in aliases_raw
    ):
        raise InvalidRequestError(f"router {router_id} aliases must be a list of strings")
    if len(set(aliases_raw)) != len(aliases_raw):
        raise InvalidRequestError(f"router {router_id} aliases must be unique")
    for alias in aliases_raw:
        if alias == router_id:
            raise InvalidRequestError(f"router {router_id} alias cannot equal its id")
        if alias in all_router_ids:
            raise InvalidRequestError(
                f"router {router_id} alias {alias!r} collides with another router"
            )
    aliases = tuple(aliases_raw)
    description = raw.get("description")
    return RouterDefinition(
        id=router_id,
        strategy=strategy,
        members=members,
        enabled=_parse_bool(raw.get("enabled"), True),
        listed=_parse_bool(raw.get("listed"), True),
        aliases=aliases,
        description=str(description) if description is not None else None,
        builtin=False,
        source=source,
    )


def _load_router_definitions_uncached(settings: Settings) -> dict[str, RouterDefinition]:
    strategies = load_strategy_definitions(settings)
    definitions = _builtin_router_definitions(settings)
    config_specs, config_builtin_overrides = _config_router_specs(settings)
    # Apply config hide/disable on built-ins unless runtime API overrides.
    for router_id, override in config_builtin_overrides.items():
        current = definitions[router_id]
        runtime = _BUILTIN_STATE.get(router_id, {})
        definitions[router_id] = RouterDefinition(
            id=current.id,
            strategy=current.strategy,
            members=current.members,
            enabled=runtime.get("enabled", override.get("enabled", current.enabled)),
            listed=runtime.get("listed", override.get("listed", current.listed)),
            aliases=current.aliases,
            description=current.description,
            builtin=True,
            source="builtin",
        )
    all_ids = set(definitions)
    for spec in config_specs:
        spec_id = spec.get("id")
        if isinstance(spec_id, str):
            all_ids.add(spec_id)
    all_ids.update(_RUNTIME_ROUTER_SPECS)
    for raw in config_specs:
        definition = _parse_router_spec(
            raw,
            settings=settings,
            strategies=strategies,
            all_router_ids=all_ids,
            source="config",
        )
        definitions[definition.id] = definition
    for router_id, raw in _RUNTIME_ROUTER_SPECS.items():
        if router_id in _DELETED_ROUTERS:
            continue
        definition = _parse_router_spec(
            raw,
            settings=settings,
            strategies=strategies,
            all_router_ids=all_ids,
            source="runtime",
        )
        definitions[definition.id] = definition
    _validate_router_alias_collisions(definitions, settings)
    return definitions


def load_router_definitions(settings: Settings) -> dict[str, RouterDefinition]:
    key = (id(settings), hotpath_generation())
    with _DEFINITIONS_CACHE_LOCK:
        cached = _ROUTER_DEFINITIONS_CACHE.get(key)
        if cached is not None and cached[0] is settings:
            _DEFINITIONS_CACHE_STATS["hits"] += 1
            return cached[1]
    definitions = _load_router_definitions_uncached(settings)
    with _DEFINITIONS_CACHE_LOCK:
        if len(_ROUTER_DEFINITIONS_CACHE) >= 16:
            _ROUTER_DEFINITIONS_CACHE.clear()
        _ROUTER_DEFINITIONS_CACHE[key] = (settings, definitions)
        _DEFINITIONS_CACHE_STATS["misses"] += 1
    return definitions


def find_router_by_id_or_alias(
    definitions: Mapping[str, RouterDefinition], router_id: str
) -> RouterDefinition | None:
    direct = definitions.get(router_id)
    if direct is not None:
        return direct
    for definition in definitions.values():
        if router_id in definition.aliases:
            return definition
    return None


def lookup_router(model: str, *, settings: Settings | None = None) -> RouterDefinition | None:
    if not isinstance(model, str) or not model:
        return None
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    definitions = load_router_definitions(settings)
    return find_router_by_id_or_alias(definitions, model)


# ── Benchmarks ──────────────────────────────────────────────────────────────


def _benchmark_float(raw: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key in raw and raw.get(key) is not None:
            value = raw.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidRequestError(f"benchmark field {key} must be a number")
            return float(value)
    return None


def _parse_benchmark_metric_versions(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise InvalidRequestError("benchmark metric_versions must be an object")
    result: dict[str, str] = {}
    for key, value in raw.items():
        normalised = key.replace("_", "-") if isinstance(key, str) else key
        if normalised not in {"intelligence", "cost-per-task", "time-per-task", "price"}:
            continue
        if isinstance(value, Mapping):
            value = value.get("version")
        if isinstance(value, str) and value:
            result[str(normalised)] = value
    return result


def _parse_benchmarks(settings: Settings) -> list[BenchmarkEntry]:
    entries: list[BenchmarkEntry] = []
    for raw in settings.benchmarks:
        if not isinstance(raw, Mapping):
            raise InvalidRequestError("BENCHMARKS_JSON entries must be objects")
        model = raw.get("model") or raw.get("id")
        if not isinstance(model, str) or not model:
            raise InvalidRequestError("benchmark entry needs a model id")
        metric_versions = _parse_benchmark_metric_versions(raw.get("metric_versions"))
        provider = raw.get("provider")
        dialect = raw.get("dialect")
        effort = raw.get("reasoning_effort", raw.get("reasoning-effort"))
        source = raw.get("source")
        updated_at = raw.get("updated_at")
        entries.append(
            BenchmarkEntry(
                model=model,
                provider=str(provider) if provider is not None else None,
                dialect=str(dialect) if dialect is not None else None,
                reasoning_effort=str(effort) if effort is not None else None,
                intelligence=_benchmark_float(
                    raw, "intelligence", "intelligence_score", "quality", "quality_score"
                ),
                time_per_task=_benchmark_float(
                    raw, "time_per_task", "time-per-task", "time_per_task_ms"
                ),
                cost_per_task=_benchmark_float(
                    raw, "cost_per_task", "cost-per-task", "cost_per_task_usd"
                ),
                metric_versions=metric_versions,
                source=str(source) if source is not None else None,
                updated_at=str(updated_at) if updated_at is not None else None,
            )
        )
    return entries


def _request_reasoning_effort(body: Mapping[str, Any] | None) -> str | None:
    if not body:
        return None
    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort:
        return effort
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping):
        nested = reasoning.get("effort")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _select_benchmark(
    benchmarks: Sequence[BenchmarkEntry],
    entry: ModelEntry,
    *,
    dialect: str,
    provider_ids: set[str],
    reasoning_effort: str | None,
) -> BenchmarkEntry | None:
    identifiers = set(entry.all_ids)
    matches = [
        benchmark
        for benchmark in benchmarks
        if benchmark.model in identifiers
        and (benchmark.dialect is None or benchmark.dialect == dialect)
        and (benchmark.provider is None or benchmark.provider in provider_ids)
    ]
    if not matches:
        return None
    if reasoning_effort is not None:
        exact = [item for item in matches if item.reasoning_effort == reasoning_effort]
        if exact:
            return exact[0]
        base = [item for item in matches if item.reasoning_effort is None]
        return base[0] if base else None
    base = [item for item in matches if item.reasoning_effort is None]
    return base[0] if base else None


# ── Capability eligibility ──────────────────────────────────────────────────


def _is_requested(value: Any) -> bool:
    if value is None:
        return False
    return not (isinstance(value, (list, dict, str)) and len(value) == 0)


def _image_or_file_parts(messages: Any) -> tuple[bool, bool]:
    images = False
    files = False
    if not isinstance(messages, list):
        return images, files
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, Mapping):
                continue
            part_type = part.get("type")
            if part_type in IMAGE_PART_TYPES:
                images = True
            elif part_type in FILE_PART_TYPES:
                files = True
    return images, files


def _web_search_requested(body: Mapping[str, Any]) -> bool:
    for field_name in WEB_SEARCH_FIELDS:
        if _is_requested(body.get(field_name)):
            return True
    tools = body.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, Mapping) and tool.get("type") in WEB_SEARCH_TOOL_TYPES:
                return True
    return False


def _non_search_tools_requested(body: Mapping[str, Any]) -> bool:
    for field_name in TOOLS_FIELDS:
        if field_name == "tools":
            tools = body.get("tools")
            if isinstance(tools, list):
                if any(
                    not (isinstance(tool, Mapping) and tool.get("type") in WEB_SEARCH_TOOL_TYPES)
                    for tool in tools
                ):
                    return True
            elif _is_requested(tools):
                return True
        elif _is_requested(body.get(field_name)):
            return True
    return False


def _structured_output_requested(body: Mapping[str, Any]) -> bool:
    fmt = body.get("response_format")
    return isinstance(fmt, Mapping) and fmt.get("type") in {"json_object", "json_schema"}


def capability_reasons(
    capabilities: ModelCapabilities,
    body: Mapping[str, Any] | None,
    *,
    context_window: int | None = None,
) -> list[dict[str, Any]]:
    """Reasons this capability profile cannot honour the request."""
    reasons: list[dict[str, Any]] = []

    def add(field: str, reason: str, value: Any) -> None:
        reasons.append(
            {
                "code": "capability_ineligible",
                "field": field,
                "reason": reason,
                "value": value,
            }
        )

    if body is None:
        return reasons
    if body.get("stream") in {True, "true", "True"} and not capabilities.streaming:
        add("stream", "streaming_not_supported", capabilities.streaming)
    if _non_search_tools_requested(body) and not capabilities.tools:
        add("tools", "tools_not_supported", capabilities.tools)
    if _structured_output_requested(body) and not capabilities.structured_output:
        add("response_format", "structured_output_not_supported", capabilities.structured_output)
    if not capabilities.reasoning and any(_is_requested(body.get(f)) for f in REASONING_FIELDS):
        add("reasoning", "reasoning_not_supported", capabilities.reasoning)
    images, files = _image_or_file_parts(body.get("messages"))
    if images and not capabilities.images:
        add("messages", "images_not_supported", capabilities.images)
    if (files or _is_requested(body.get("files"))) and not capabilities.files:
        add("messages", "files_not_supported", capabilities.files)
    if _web_search_requested(body) and not capabilities.web_search:
        add("web_search", "web_search_not_supported", capabilities.web_search)
    if context_window is None and is_self_contained_text_request(body):
        allowed, estimated = context_window_allows(body, capabilities.context_window)
        if not allowed:
            add(
                "messages",
                "context_window_exceeded",
                {"estimated_tokens": estimated, "context_window": capabilities.context_window},
            )
    elif context_window is not None and is_self_contained_text_request(body):
        allowed, estimated = context_window_allows(body, context_window)
        if not allowed:
            add(
                "messages",
                "context_window_exceeded",
                {"estimated_tokens": estimated, "context_window": context_window},
            )
    return reasons


# ── Router evaluation ───────────────────────────────────────────────────────


def _apply_preference(
    offers: Sequence[ProviderOffer], preference: tuple[str, ...] | None
) -> tuple[ProviderOffer, ...]:
    if not preference:
        return tuple(offers)
    positions = {provider: index for index, provider in enumerate(preference)}
    indexed = list(enumerate(offers))
    indexed.sort(
        key=lambda pair: (
            positions.get(pair[1].provider, len(positions)),
            pair[0],
        )
    )
    return tuple(offer for _, offer in indexed)


def _price_basis(
    eligible_offers: Sequence[ProviderOffer],
) -> tuple[list[tuple[ProviderOffer, float, float]], dict[str, Any] | None]:
    """Return complete (offer, input, output) rates or a price exclusion reason."""
    priced: list[tuple[ProviderOffer, float, float]] = []
    for offer in eligible_offers:
        if offer.input_price_per_1k is None or offer.output_price_per_1k is None:
            return [], {
                "code": "price_unavailable",
                "fact": "price",
                "provider": offer.provider,
                "reason": (f"eligible provider {offer.provider} lacks matching input/output rates"),
                "value": {
                    "input_price_per_1k": offer.input_price_per_1k,
                    "output_price_per_1k": offer.output_price_per_1k,
                },
            }
        priced.append((offer, float(offer.input_price_per_1k), float(offer.output_price_per_1k)))
    if not priced:
        return [], {
            "code": "price_unavailable",
            "fact": "price",
            "reason": "no eligible priced providers",
            "value": None,
        }
    return priced, None


def _build_facts(
    entry: ModelEntry,
    eligible_offers: Sequence[ProviderOffer],
    *,
    strategy: StrategyDefinition,
    benchmarks: Sequence[BenchmarkEntry],
    dialect: str,
    body: Mapping[str, Any] | None,
) -> tuple[
    dict[str, float | None],
    list[dict[str, Any]],
    dict[str, str],
    dict[str, dict[str, Any]],
    ProviderOffer,
]:
    reasoning_effort = _request_reasoning_effort(body)
    provider_ids = {offer.provider for offer in eligible_offers}
    benchmark = _select_benchmark(
        benchmarks,
        entry,
        dialect=dialect,
        provider_ids=provider_ids,
        reasoning_effort=reasoning_effort,
    )
    representative = eligible_offers[0]
    if benchmark is not None and benchmark.provider is not None:
        for offer in eligible_offers:
            if offer.provider == benchmark.provider:
                representative = offer
                break

    facts: dict[str, float | None] = {
        "intelligence": None,
        "cost-per-task": None,
        "time-per-task": None,
        "price": None,
    }
    evidence: list[dict[str, Any]] = []
    metric_versions: dict[str, str] = {}
    fact_errors: dict[str, dict[str, Any]] = {}

    benchmark_versions = dict(benchmark.metric_versions) if benchmark is not None else {}

    def record_fact(
        fact: str, value: float | None, *, kind: str, detail: dict[str, Any] | None = None
    ) -> None:
        facts[fact] = value
        if value is None:
            return
        version = strategy_metric_version(
            strategy,
            fact,
            benchmark_versions.get(fact),
        )
        metric_versions[fact] = version
        evidence.append(
            {
                "fact": fact,
                "value": value,
                "metric_version": version,
                "source": ("benchmark" if kind == "benchmark" else "catalogue"),
                "detail": detail or {},
            }
        )

    if benchmark is not None:
        record_fact(
            "intelligence",
            benchmark.intelligence,
            kind="benchmark",
            detail={
                "provider": benchmark.provider,
                "source": benchmark.source,
                "updated_at": benchmark.updated_at,
                "reasoning_effort": benchmark.reasoning_effort,
            },
        )
        record_fact(
            "time-per-task",
            benchmark.time_per_task,
            kind="benchmark",
            detail={
                "provider": benchmark.provider,
                "source": benchmark.source,
                "updated_at": benchmark.updated_at,
                "reasoning_effort": benchmark.reasoning_effort,
            },
        )

    priced, price_error = _price_basis(eligible_offers)
    if price_error is not None:
        fact_errors["price"] = price_error
        fact_errors["cost-per-task"] = {**price_error, "fact": "cost-per-task"}
    else:
        cheapest_price = min(
            ((offer, input_rate, output_rate) for offer, input_rate, output_rate in priced),
            key=lambda item: (
                strategy.input_weight * item[1] + strategy.output_weight * item[2],
                item[0].provider,
            ),
        )
        blended = (
            strategy.input_weight * cheapest_price[1] + strategy.output_weight * cheapest_price[2]
        )
        record_fact(
            "price",
            blended,
            kind="catalogue",
            detail={
                "provider": cheapest_price[0].provider,
                "input_price_per_1k": cheapest_price[1],
                "output_price_per_1k": cheapest_price[2],
                "input_weight": strategy.input_weight,
                "output_weight": strategy.output_weight,
            },
        )
        if benchmark is not None and benchmark.cost_per_task is not None:
            record_fact(
                "cost-per-task",
                benchmark.cost_per_task,
                kind="benchmark",
                detail={
                    "provider": benchmark.provider,
                    "source": benchmark.source,
                    "updated_at": benchmark.updated_at,
                    "reasoning_effort": benchmark.reasoning_effort,
                },
            )
        else:
            cheapest_task = min(
                (
                    (
                        offer,
                        (
                            input_rate * strategy.input_tokens / 1000.0
                            + output_rate * strategy.output_tokens / 1000.0
                        ),
                    )
                    for offer, input_rate, output_rate in priced
                ),
                key=lambda item: (item[1], item[0].provider),
            )
            record_fact(
                "cost-per-task",
                cheapest_task[1],
                kind="catalogue",
                detail={
                    "provider": cheapest_task[0].provider,
                    "input_tokens": strategy.input_tokens,
                    "output_tokens": strategy.output_tokens,
                },
            )
    if (
        benchmark is not None
        and benchmark.cost_per_task is not None
        and facts["cost-per-task"] is None
    ):
        record_fact(
            "cost-per-task",
            benchmark.cost_per_task,
            kind="benchmark",
            detail={
                "provider": benchmark.provider,
                "source": benchmark.source,
                "updated_at": benchmark.updated_at,
                "reasoning_effort": benchmark.reasoning_effort,
            },
        )
    return facts, evidence, metric_versions, fact_errors, representative


def _router_members(
    router: RouterDefinition,
    catalogue: Catalogue,
) -> list[Any]:
    if router.members is not None:
        return list(router.members)
    return [entry for entry in catalogue.entries if entry.source != "router"]


def _evaluate_router(
    router: RouterDefinition,
    *,
    dialect: str,
    settings: Settings,
    catalogue: Catalogue,
    request_body: Mapping[str, Any] | None = None,
    provider_allow: tuple[str, ...] | None = None,
    provider_order: tuple[str, ...] | None = None,
    key_models: list[str] | None = None,
) -> RouterEvaluation:
    from opengateway.catalogue import (
        _route_for_dialect,
        key_access_for_entry,
        offer_key_configured,
        order_route_offers,
    )

    benchmarks = _parse_benchmarks(settings)
    router_allowed = True
    if key_models is not None:
        router_allowed = router.id in key_models or any(
            alias in key_models for alias in router.aliases
        )
    ranked: list[tuple[int, RankedMember]] = []
    excluded: list[ExcludedMember] = []
    strategy = router.strategy

    def add_excluded(entry_id: str, reason: dict[str, Any]) -> None:
        excluded.append(ExcludedMember(entry_id, [reason]))

    member_items = _router_members(router, catalogue)
    for index, item in enumerate(member_items):
        if isinstance(item, str):
            entry = catalogue.find(item)
            if entry is None:
                add_excluded(
                    item,
                    {
                        "code": "unknown_model",
                        "model": item,
                        "reason": f"unknown router member: {item}",
                        "value": None,
                    },
                )
                continue
        else:
            entry = item

        if not entry.enabled:
            add_excluded(
                entry.id,
                {
                    "code": "model_disabled",
                    "model": entry.id,
                    "reason": f"member {entry.id} is disabled",
                    "value": False,
                },
            )
            continue
        if (
            key_models is not None
            and not router_allowed
            and not key_access_for_entry(entry, key_models)
        ):
            add_excluded(
                entry.id,
                {
                    "code": "key_not_allowed",
                    "model": entry.id,
                    "reason": f"key is not allowed to use member {entry.id}",
                    "value": key_models,
                },
            )
            continue
        route = _route_for_dialect(entry, dialect)
        if route is None:
            add_excluded(
                entry.id,
                {
                    "code": "dialect_not_supported",
                    "model": entry.id,
                    "dialect": dialect,
                    "reason": f"member {entry.id} has no {dialect} route",
                    "value": dialect,
                },
            )
            continue

        ordered, _override = order_route_offers(entry, route, dialect)
        if provider_allow is not None:
            ordered = tuple(offer for offer in ordered if offer.provider in provider_allow)
        ordered = _apply_preference(ordered, provider_order)

        if (
            request_body is not None
            and route.context_window is not None
            and is_self_contained_text_request(request_body)
        ):
            allowed, estimated = context_window_allows(request_body, route.context_window)
            if not allowed:
                add_excluded(
                    entry.id,
                    {
                        "code": "context_window_exceeded",
                        "model": entry.id,
                        "reason": (
                            f"estimated {estimated} tokens exceed context window "
                            f"{route.context_window}"
                        ),
                        "value": {
                            "estimated_tokens": estimated,
                            "context_window": route.context_window,
                        },
                    },
                )
                continue

        eligible_offers: list[ProviderOffer] = []
        offer_reasons: list[dict[str, Any]] = []
        for offer in ordered:
            if not offer.enabled:
                offer_reasons.append(
                    {
                        "code": "provider_off",
                        "model": entry.id,
                        "provider": offer.provider,
                        "reason": f"provider {offer.provider} is disabled",
                        "value": False,
                    }
                )
                continue
            if provider_allow is not None and offer.provider not in provider_allow:
                offer_reasons.append(
                    {
                        "code": "provider_not_allowed",
                        "model": entry.id,
                        "provider": offer.provider,
                        "reason": f"provider {offer.provider} is not allowed by request",
                        "value": list(provider_allow),
                    }
                )
                continue
            if not offer_key_configured(offer, settings):
                offer_reasons.append(
                    {
                        "code": "needs_provider_key",
                        "model": entry.id,
                        "provider": offer.provider,
                        "reason": f"provider {offer.provider} has no configured credential",
                        "value": None,
                    }
                )
                continue
            caps = capabilities_for(entry.id, offer.module)
            reasons = capability_reasons(caps, request_body)
            if reasons:
                offer_reasons.extend(
                    {**reason, "model": entry.id, "provider": offer.provider} for reason in reasons
                )
                continue
            eligible_offers.append(offer)

        if not eligible_offers:
            if not offer_reasons:
                offer_reasons.append(
                    {
                        "code": "provider_off",
                        "model": entry.id,
                        "reason": f"no eligible provider for member {entry.id}",
                        "value": [],
                    }
                )
            # If the member was excluded only because provider headers filtered
            # every provider, keep the ADR-006 provider-not-served semantics at
            # the router level as an exclusion reason.
            excluded.append(ExcludedMember(entry.id, offer_reasons))
            continue

        if (
            router.builtin
            and _select_benchmark(
                benchmarks,
                entry,
                dialect=dialect,
                provider_ids={offer.provider for offer in eligible_offers},
                reasoning_effort=_request_reasoning_effort(request_body),
            )
            is None
        ):
            add_excluded(
                entry.id,
                {
                    "code": "missing_benchmark",
                    "model": entry.id,
                    "reason": f"no benchmark data for member {entry.id}",
                    "value": None,
                },
            )
            continue

        facts, evidence, metric_versions, fact_errors, representative = _build_facts(
            entry,
            eligible_offers,
            strategy=strategy,
            benchmarks=benchmarks,
            dialect=dialect,
            body=request_body,
        )
        decision = evaluate_member(strategy, facts)
        if not decision.eligible:
            reason = dict(decision.reason or {"code": "strategy_excluded", "reason": "excluded"})
            fact = reason.get("fact")
            if isinstance(fact, str) and fact in fact_errors:
                reason = {**reason, **fact_errors[fact]}
            reason.setdefault("model", entry.id)
            excluded.append(ExcludedMember(entry.id, [reason]))
            continue
        ranked.append(
            (
                index,
                RankedMember(
                    entry=entry,
                    offers=tuple(eligible_offers),
                    representative_offer=representative,
                    facts=facts,
                    evidence=evidence,
                    metric_versions=metric_versions,
                    sort_values=decision.sort_values,
                ),
            )
        )

    if strategy.kind == "ordered":
        ranked.sort(key=lambda pair: pair[0])
    else:
        ranked.sort(
            key=lambda pair: (
                pair[1].sort_values,
                pair[1].entry.id,
            )
        )
    ranked_members = [member for _, member in ranked]
    excluded_sorted = sorted(excluded, key=lambda item: item.model)

    metric_versions_all: dict[str, str] = {}
    for member in ranked_members:
        metric_versions_all.update(member.metric_versions)
    if strategy.metric_versions:
        metric_versions_all.update(strategy.metric_versions)
    evidence_payload = {
        "strategy_digest": strategy.digest,
        "metric_versions": metric_versions_all,
        "ranked": [
            {
                "model": member.entry.id,
                "provider": member.representative_offer.provider,
                "facts": member.facts,
                "evidence": member.evidence,
            }
            for member in ranked_members
        ],
        "excluded": [
            {"model": member.model, "reasons": member.reasons} for member in excluded_sorted
        ],
    }
    evidence_digest = sha256_hex(evidence_payload)
    return RouterEvaluation(
        router=router,
        dialect=dialect,
        ranked=ranked_members,
        excluded=excluded_sorted,
        metric_versions=metric_versions_all,
        evidence_digest=evidence_digest,
    )


def evaluate_router(
    router_id: str,
    *,
    dialect: str = "openai",
    settings: Settings | None = None,
    catalogue: Catalogue | None = None,
    request_body: Mapping[str, Any] | None = None,
    provider_allow: tuple[str, ...] | None = None,
    provider_order: tuple[str, ...] | None = None,
    key_models: list[str] | None = None,
) -> RouterEvaluation:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if catalogue is None:
        from opengateway.catalogue import get_catalogue

        catalogue = get_catalogue(settings)
    definitions = load_router_definitions(settings)
    router = find_router_by_id_or_alias(definitions, router_id)
    if router is None:
        raise ModelNotFoundError(f"Unknown router: {router_id}")
    return _evaluate_router(
        router,
        dialect=dialect,
        settings=settings,
        catalogue=catalogue,
        request_body=request_body,
        provider_allow=provider_allow,
        provider_order=provider_order,
        key_models=key_models,
    )


def explain_router(
    router_id: str,
    *,
    dialect: str = "openai",
    settings: Settings | None = None,
    catalogue: Catalogue | None = None,
    request_body: Mapping[str, Any] | None = None,
    provider_allow: tuple[str, ...] | None = None,
    provider_order: tuple[str, ...] | None = None,
    key_models: list[str] | None = None,
) -> dict[str, Any]:
    return evaluate_router(
        router_id,
        dialect=dialect,
        settings=settings,
        catalogue=catalogue,
        request_body=request_body,
        provider_allow=provider_allow,
        provider_order=provider_order,
        key_models=key_models,
    ).to_dict()


# ── Config/control-plane CRUD helpers (full API #138) ───────────────────────


def _normalise_strategy_spec(
    spec: Mapping[str, Any], *, strategy_id: str | None = None
) -> dict[str, Any]:
    definition = validate_strategy(spec, strategy_id=strategy_id, source="runtime")
    raw = definition.to_dict()
    raw.pop("digest", None)
    raw.pop("source", None)
    raw["id"] = definition.id
    return raw


def _validate_members_exist(members: Sequence[str], settings: Settings) -> None:
    from opengateway.catalogue import get_catalogue

    catalogue = get_catalogue(settings)
    for member in members:
        if catalogue.find(member) is None:
            raise InvalidRequestError(f"router member is an unknown model: {member}")


def list_strategies(*, settings: Settings | None = None) -> list[dict[str, Any]]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    return [
        definition.to_dict()
        for _, definition in sorted(load_strategy_definitions(settings).items())
    ]


def get_strategy(strategy_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    definitions = load_strategy_definitions(settings)
    definition = definitions.get(strategy_id)
    if definition is None:
        raise InvalidStrategyError(f"unknown strategy: {strategy_id}")
    return definition.to_dict()


def create_strategy(spec: Mapping[str, Any], *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if not isinstance(spec, Mapping):
        raise InvalidStrategyError("strategy definition must be an object")
    strategy_id = spec.get("id")
    if not isinstance(strategy_id, str) or not strategy_id:
        raise InvalidStrategyError("strategy entry needs a non-empty id")
    if strategy_id in builtin_strategies():
        raise InvalidRequestError(f"built-in strategy cannot be replaced: {strategy_id}")
    if strategy_id in load_strategy_definitions(settings):
        raise InvalidRequestError(f"strategy already exists: {strategy_id}")
    raw = _normalise_strategy_spec(spec, strategy_id=strategy_id)
    _DELETED_STRATEGIES.discard(strategy_id)
    _RUNTIME_STRATEGY_SPECS[strategy_id] = raw
    invalidate_hotpath_caches()
    return validate_strategy(raw, strategy_id=strategy_id, source="runtime").to_dict()


def update_strategy(
    strategy_id: str,
    patch: Mapping[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if strategy_id in builtin_strategies():
        raise InvalidRequestError(f"built-in strategy cannot be edited: {strategy_id}")
    definitions = load_strategy_definitions(settings)
    existing = definitions.get(strategy_id)
    if existing is None:
        raise InvalidStrategyError(f"unknown strategy: {strategy_id}")
    if not isinstance(patch, Mapping):
        raise InvalidStrategyError("strategy update must be an object")
    existing_raw = _RUNTIME_STRATEGY_SPECS.get(strategy_id)
    if existing_raw is None:
        for raw in settings.strategies:
            if isinstance(raw, Mapping) and raw.get("id") == strategy_id:
                existing_raw = dict(raw)
                break
    if existing_raw is None:
        existing_raw = _normalise_strategy_spec(existing.to_dict(), strategy_id=strategy_id)
    merged = {**existing_raw, **dict(patch)}
    if "id" in patch and patch.get("id") != strategy_id:
        raise InvalidStrategyError("strategy id cannot be changed")
    merged["id"] = strategy_id
    raw = _normalise_strategy_spec(merged, strategy_id=strategy_id)
    _DELETED_STRATEGIES.discard(strategy_id)
    _RUNTIME_STRATEGY_SPECS[strategy_id] = raw
    invalidate_hotpath_caches()
    return validate_strategy(raw, strategy_id=strategy_id, source="runtime").to_dict()


def delete_strategy(strategy_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if strategy_id in builtin_strategies():
        raise InvalidRequestError(f"built-in strategy cannot be deleted: {strategy_id}")
    definitions = load_strategy_definitions(settings)
    if strategy_id not in definitions:
        raise InvalidStrategyError(f"unknown strategy: {strategy_id}")
    for router in load_router_definitions(settings).values():
        if router.strategy.id == strategy_id:
            raise InvalidRequestError(f"strategy {strategy_id} is in use by router {router.id}")
    _RUNTIME_STRATEGY_SPECS.pop(strategy_id, None)
    _DELETED_STRATEGIES.add(strategy_id)
    invalidate_hotpath_caches()
    return {"id": strategy_id, "deleted": True}


def list_routers(*, settings: Settings | None = None) -> list[dict[str, Any]]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    return [
        definition.to_dict() for _, definition in sorted(load_router_definitions(settings).items())
    ]


def get_router(router_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    definition = find_router_by_id_or_alias(load_router_definitions(settings), router_id)
    if definition is None:
        raise ModelNotFoundError(f"Unknown router: {router_id}")
    return definition.to_dict()


def create_router(spec: Mapping[str, Any], *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if not isinstance(spec, Mapping):
        raise InvalidRequestError("router definition must be an object")
    raw = dict(spec)
    router_id = raw.get("id")
    if not isinstance(router_id, str) or not router_id:
        raise InvalidRequestError("router entry needs a non-empty id")
    if router_id.startswith(RESERVED_ROUTER_PREFIX):
        raise InvalidRequestError(
            f"router id prefix {RESERVED_ROUTER_PREFIX!r} is reserved for built-in routers"
        )
    definitions = load_router_definitions(settings)
    if find_router_by_id_or_alias(definitions, router_id) is not None:
        raise InvalidRequestError(f"router already exists: {router_id}")
    strategies = load_strategy_definitions(settings)
    all_ids = set(definitions) | {router_id}
    raw.setdefault("enabled", True)
    raw.setdefault("listed", True)
    definition = _parse_router_spec(
        raw,
        settings=settings,
        strategies=strategies,
        all_router_ids=all_ids,
        source="runtime",
    )
    combined = {**definitions, definition.id: definition}
    _validate_router_alias_collisions(combined, settings)
    if definition.members is not None:
        _validate_members_exist(definition.members, settings)
    _DELETED_ROUTERS.discard(router_id)
    _RUNTIME_ROUTER_SPECS[router_id] = raw
    invalidate_hotpath_caches()
    return definition.to_dict()


def update_router(
    router_id: str,
    patch: Mapping[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    if not isinstance(patch, Mapping):
        raise InvalidRequestError("router update must be an object")
    definitions = load_router_definitions(settings)
    existing = find_router_by_id_or_alias(definitions, router_id)
    if existing is None:
        raise ModelNotFoundError(f"Unknown router: {router_id}")
    if existing.builtin:
        extra = set(patch) - {"enabled", "listed"}
        if extra:
            raise InvalidRequestError(
                f"built-in router {existing.id} can only be hidden or disabled"
            )
        state = _BUILTIN_STATE.setdefault(existing.id, {})
        if "enabled" in patch:
            state["enabled"] = _parse_bool(patch.get("enabled"), existing.enabled)
        if "listed" in patch:
            state["listed"] = _parse_bool(patch.get("listed"), existing.listed)
        invalidate_hotpath_caches()
        updated = _builtin_router_definitions(settings)[existing.id]
        return updated.to_dict()
    if "id" in patch and patch.get("id") != existing.id:
        raise InvalidRequestError("router id cannot be changed")
    existing_raw = _RUNTIME_ROUTER_SPECS.get(existing.id)
    if existing_raw is None:
        for raw in (*settings.routers, *_router_like_models(settings)):
            if isinstance(raw, Mapping) and raw.get("id") == existing.id:
                existing_raw = dict(raw)
                break
    if existing_raw is None:
        existing_raw = existing.to_dict()
        existing_raw["strategy"] = existing.strategy.id
    merged = {**existing_raw, **dict(patch)}
    merged["id"] = existing.id
    strategies = load_strategy_definitions(settings)
    all_ids = set(definitions)
    definition = _parse_router_spec(
        merged,
        settings=settings,
        strategies=strategies,
        all_router_ids=all_ids,
        source="runtime",
    )
    combined = {**definitions, definition.id: definition}
    _validate_router_alias_collisions(combined, settings)
    if definition.members is not None:
        _validate_members_exist(definition.members, settings)
    _RUNTIME_ROUTER_SPECS[existing.id] = merged
    invalidate_hotpath_caches()
    return definition.to_dict()


def delete_router(router_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    if settings is None:
        from opengateway.config import get_settings

        settings = get_settings()
    definitions = load_router_definitions(settings)
    existing = find_router_by_id_or_alias(definitions, router_id)
    if existing is None:
        raise ModelNotFoundError(f"Unknown router: {router_id}")
    if existing.builtin:
        raise InvalidRequestError(f"built-in router cannot be deleted: {existing.id}")
    _RUNTIME_ROUTER_SPECS.pop(existing.id, None)
    _DELETED_ROUTERS.add(existing.id)
    invalidate_hotpath_caches()
    return {"id": existing.id, "deleted": True}


def set_builtin_router_state(
    router_id: str,
    *,
    enabled: bool | None = None,
    listed: bool | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if router_id not in BUILTIN_ROUTER_IDS:
        raise ModelNotFoundError(f"Unknown built-in router: {router_id}")
    patch: dict[str, Any] = {}
    if enabled is not None:
        patch["enabled"] = enabled
    if listed is not None:
        patch["listed"] = listed
    return update_router(router_id, patch, settings=settings)


def router_metric_versions(router: RouterDefinition) -> dict[str, str]:
    return dict(router.strategy.metric_versions)


def canonical_router_digest(router: RouterDefinition) -> str:
    return sha256_hex(canonical_json(router.to_dict()))
