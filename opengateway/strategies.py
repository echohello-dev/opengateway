"""Declarative routing strategies and the ``strategy-tree.v1`` DSL (ADR-007).

A strategy scores and filters router member models using facts derived from
benchmark data and the model catalogue. Built-in strategies are ``ordered``,
``cheapest`` and ``highest_quality``. Custom strategies use a small
declarative pipeline of filter steps followed by one final sort step.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from opengateway.errors import InvalidStrategyError

STRATEGY_SCHEMA_VERSION = "strategy-tree.v1"
STRATEGY_MAX_STEPS = 8
SORT_MIN_FACTS = 1
SORT_MAX_FACTS = 4
FACTS = ("intelligence", "cost-per-task", "time-per-task", "price")
BENCHMARK_FACTS = frozenset({"intelligence", "time-per-task"})
FILTER_OPS = (">=", "<=", ">", "<")
SORT_ORDERS = ("asc", "desc")
BUILTIN_STRATEGY_IDS = ("ordered", "cheapest", "highest_quality")
DEFAULT_METRIC_VERSIONS = {
    "intelligence": "benchmark-v1",
    "cost-per-task": "catalogue-v1",
    "time-per-task": "benchmark-v1",
    "price": "catalogue-v1",
}
DEFAULT_INPUT_TOKENS = 1000
DEFAULT_OUTPUT_TOKENS = 500
DEFAULT_INPUT_WEIGHT = 0.5
DEFAULT_OUTPUT_WEIGHT = 0.5
MAX_FILTER_DEPTH = 16
MAX_FILTER_CHILDREN = 64
_STRATEGY_FIELDS = frozenset(
    {
        "id",
        "type",
        "strategy",
        "kind",
        "schema",
        "version",
        "pipeline",
        "steps",
        "filter",
        "sort",
        "metric_versions",
        "price",
        "price_weights",
        "blended_price",
        "token_assumption",
        "tokens",
        "task_tokens",
    }
)
_FILTER_FIELDS = frozenset({"fact", "op", "value", *FILTER_OPS, "gte", "lte", "gt", "lt"})
_SORT_FIELDS = frozenset({"fact", "order", "direction"})

StrategyKind = Literal["ordered", "cheapest", "highest_quality", "custom"]


def _invalid(message: str) -> InvalidStrategyError:
    return InvalidStrategyError(message)


def canonical_json(value: Any) -> str:
    """Deterministic JSON for strategy and evidence digests."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class FilterNode:
    """One filter condition or an ``and`` group of conditions."""

    op: str
    fact: str | None = None
    value: float | None = None
    children: tuple[FilterNode, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        if self.op == "and":
            return {"and": [child.to_dict() for child in self.children]}
        return {"fact": self.fact, "op": self.op, "value": self.value}


@dataclass(frozen=True, slots=True)
class SortKey:
    fact: str
    order: Literal["asc", "desc"] = "desc"

    def to_dict(self) -> dict[str, Any]:
        return {"fact": self.fact, "order": self.order}


@dataclass(frozen=True, slots=True)
class PipelineStep:
    kind: Literal["filter", "sort"]
    condition: FilterNode | None = None
    sort: tuple[SortKey, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "filter":
            assert self.condition is not None
            return {"filter": self.condition.to_dict()}
        return {"sort": [key.to_dict() for key in self.sort]}


@dataclass(frozen=True, slots=True)
class StrategyDefinition:
    """Validated, content-addressed strategy definition."""

    id: str
    kind: StrategyKind
    schema_version: str
    digest: str
    metric_versions: Mapping[str, str]
    pipeline: tuple[PipelineStep, ...]
    input_weight: float
    output_weight: float
    input_tokens: int
    output_tokens: int
    source: str = "builtin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.kind,
            "schema": self.schema_version,
            "digest": self.digest,
            "metric_versions": dict(self.metric_versions),
            "pipeline": [step.to_dict() for step in self.pipeline],
            "price": {
                "input_weight": self.input_weight,
                "output_weight": self.output_weight,
            },
            "token_assumption": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            },
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    """Result of applying a strategy to one member's facts."""

    eligible: bool
    sort_values: tuple[float, ...] = ()
    reason: dict[str, Any] | None = None


def _parse_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(f"strategy {field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise _invalid(f"strategy {field} must be finite")
    return number


def _parse_positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _invalid(f"strategy {field} must be a positive integer")
    return int(value)


def _normalise_fact_name(fact: Any) -> str | None:
    if not isinstance(fact, str):
        return None
    candidate = fact.strip()
    alias = candidate.replace("_", "-")
    if alias == "time-per-task":
        return "time-per-task"
    if alias == "cost-per-task":
        return "cost-per-task"
    if candidate in FACTS:
        return candidate
    return None


def _parse_filter_node(raw: Any, *, _depth: int = 0) -> FilterNode:
    if _depth > MAX_FILTER_DEPTH:
        raise _invalid(f"strategy filter nesting exceeds maximum depth ({MAX_FILTER_DEPTH})")
    if not isinstance(raw, dict):
        raise _invalid("strategy filter condition must be an object")
    if "and" in raw:
        if set(raw) != {"and"}:
            raise _invalid("strategy filter 'and' group cannot contain other keys")
        children_raw = raw.get("and")
        if not isinstance(children_raw, list) or not children_raw:
            raise _invalid("strategy filter 'and' must be a non-empty list")
        if len(children_raw) > MAX_FILTER_CHILDREN:
            raise _invalid(f"strategy filter 'and' supports at most {MAX_FILTER_CHILDREN} children")
        return FilterNode(
            op="and",
            children=tuple(_parse_filter_node(item, _depth=_depth + 1) for item in children_raw),
        )
    if "or" in raw:
        raise _invalid("strategy filter operator 'or' is not supported")
    unknown = sorted(set(raw) - _FILTER_FIELDS)
    if unknown:
        raise _invalid(f"unsupported filter field: {unknown[0]!r}")
    fact = _normalise_fact_name(raw.get("fact"))
    op = raw.get("op")
    value = raw.get("value")
    if op is None:
        for operator in FILTER_OPS:
            if operator in raw:
                op = operator
                value = raw.get(operator)
                break
    if op is None:
        for shorthand, operator in (
            ("gte", ">="),
            ("lte", "<="),
            ("gt", ">"),
            ("lt", "<"),
        ):
            if shorthand in raw:
                op = operator
                value = raw.get(shorthand)
                break
    if fact is None:
        raise _invalid(f"unsupported strategy fact: {raw.get('fact')!r}")
    if not isinstance(op, str) or op not in FILTER_OPS:
        raise _invalid(f"unsupported filter operator: {op!r}")
    return FilterNode(
        op=op,
        fact=fact,
        value=_parse_number(value, f"filter value for {fact}"),
    )


def _parse_sort_keys(raw: Any) -> tuple[SortKey, ...]:
    if isinstance(raw, dict):
        items: Sequence[Any] = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise _invalid("strategy sort must be a list of fact/order keys")
    if not (SORT_MIN_FACTS <= len(items) <= SORT_MAX_FACTS):
        raise _invalid(f"strategy sort must contain {SORT_MIN_FACTS}-{SORT_MAX_FACTS} facts")
    keys: list[SortKey] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise _invalid("strategy sort key must be an object")
        unknown = sorted(set(item) - _SORT_FIELDS)
        if unknown:
            raise _invalid(f"unsupported sort field: {unknown[0]!r}")
        fact = _normalise_fact_name(item.get("fact"))
        order = item.get("order", item.get("direction", "desc"))
        if fact is None:
            raise _invalid(f"unsupported sort fact: {item.get('fact')!r}")
        if fact in seen:
            raise _invalid(f"duplicate sort fact: {fact}")
        if not isinstance(order, str) or order not in SORT_ORDERS:
            raise _invalid(f"sort order for {fact} must be 'asc' or 'desc'")
        seen.add(fact)
        order_value: Literal["asc", "desc"] = "asc" if order == "asc" else "desc"
        keys.append(SortKey(fact=fact, order=order_value))
    return tuple(keys)


def _pipeline_from_spec(spec: Mapping[str, Any], kind: StrategyKind) -> tuple[PipelineStep, ...]:
    if kind != "custom":
        if kind == "ordered":
            return ()
        if kind == "cheapest":
            return (PipelineStep(kind="sort", sort=(SortKey("cost-per-task", "asc"),)),)
        if kind == "highest_quality":
            return (PipelineStep(kind="sort", sort=(SortKey("intelligence", "desc"),)),)

    raw_steps = spec.get("pipeline", spec.get("steps"))
    if raw_steps is None:
        raw_steps = []
        if spec.get("filter") is not None:
            raw_steps.append({"filter": spec.get("filter")})
        if spec.get("sort") is not None:
            raw_steps.append({"sort": spec.get("sort")})
    if not isinstance(raw_steps, list):
        raise _invalid("strategy pipeline must be a list of steps")
    if spec.get("sort") is not None and not any(
        isinstance(step, dict) and "sort" in step for step in raw_steps
    ):
        raw_steps = [*raw_steps, {"sort": spec.get("sort")}]
    if len(raw_steps) > STRATEGY_MAX_STEPS:
        raise _invalid(f"strategy pipeline supports at most {STRATEGY_MAX_STEPS} steps")
    steps: list[PipelineStep] = []
    sort_index: int | None = None
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict) or len(raw_step) != 1:
            raise _invalid(f"strategy pipeline step {index} must have one of 'filter' or 'sort'")
        if "filter" in raw_step:
            if sort_index is not None:
                raise _invalid("strategy pipeline filter cannot follow the final sort")
            steps.append(
                PipelineStep(kind="filter", condition=_parse_filter_node(raw_step["filter"]))
            )
        elif "sort" in raw_step:
            if sort_index is not None:
                raise _invalid("strategy pipeline may contain only one sort step")
            if index != len(raw_steps) - 1:
                raise _invalid("strategy pipeline sort must be the final step")
            sort_index = index
            steps.append(PipelineStep(kind="sort", sort=_parse_sort_keys(raw_step["sort"])))
        else:
            raise _invalid(f"strategy pipeline step {index} must be 'filter' or 'sort'")
    if sort_index is None:
        raise _invalid("strategy pipeline requires a final sort step")
    return tuple(steps)


def _parse_metric_versions(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _invalid("strategy metric_versions must be an object")
    result: dict[str, str] = {}
    for key, value in raw.items():
        fact = _normalise_fact_name(key)
        if fact is None:
            raise _invalid(f"unsupported metric version fact: {key!r}")
        if isinstance(value, Mapping):
            value = value.get("version")
        if not isinstance(value, str) or not value.strip():
            raise _invalid(f"metric version for {fact} must be a non-empty string")
        result[fact] = value.strip()
    return result


def _parse_price_weights(spec: Mapping[str, Any]) -> tuple[float, float]:
    raw = spec.get("price", spec.get("price_weights", spec.get("blended_price")))
    input_weight = DEFAULT_INPUT_WEIGHT
    output_weight = DEFAULT_OUTPUT_WEIGHT
    if raw is None:
        return input_weight, output_weight
    if not isinstance(raw, Mapping):
        raise _invalid("strategy price weights must be an object")
    nested = raw.get("weights")
    if isinstance(nested, Mapping):
        raw = {**raw, **nested}
    if "input_weight" in raw:
        input_weight = _parse_number(raw.get("input_weight"), "input_weight")
    elif "input" in raw:
        input_weight = _parse_number(raw.get("input"), "input_weight")
    if "output_weight" in raw:
        output_weight = _parse_number(raw.get("output_weight"), "output_weight")
    elif "output" in raw:
        output_weight = _parse_number(raw.get("output"), "output_weight")
    if input_weight < 0 or output_weight < 0 or input_weight + output_weight <= 0:
        raise _invalid("strategy price weights must be non-negative and not both zero")
    return input_weight, output_weight


def _parse_token_assumption(spec: Mapping[str, Any]) -> tuple[int, int]:
    raw = spec.get("token_assumption", spec.get("tokens", spec.get("task_tokens")))
    input_tokens = DEFAULT_INPUT_TOKENS
    output_tokens = DEFAULT_OUTPUT_TOKENS
    if raw is None:
        return input_tokens, output_tokens
    if not isinstance(raw, Mapping):
        raise _invalid("strategy token_assumption must be an object")
    if "input_tokens" in raw:
        input_tokens = _parse_positive_int(raw.get("input_tokens"), "input_tokens")
    elif "input" in raw:
        input_tokens = _parse_positive_int(raw.get("input"), "input_tokens")
    if "output_tokens" in raw:
        output_tokens = _parse_positive_int(raw.get("output_tokens"), "output_tokens")
    elif "output" in raw:
        output_tokens = _parse_positive_int(raw.get("output"), "output_tokens")
    return input_tokens, output_tokens


def _facts_used(pipeline: Sequence[PipelineStep]) -> set[str]:
    used: set[str] = set()

    def visit(node: FilterNode) -> None:
        if node.op == "and":
            for child in node.children:
                visit(child)
        elif node.fact is not None:
            used.add(node.fact)

    for step in pipeline:
        if step.kind == "filter":
            assert step.condition is not None
            visit(step.condition)
        else:
            used.update(key.fact for key in step.sort)
    return used


def digest_for(spec: Mapping[str, Any]) -> str:
    return sha256_hex(
        {
            "schema": spec.get("schema", STRATEGY_SCHEMA_VERSION),
            "type": spec.get("type"),
            "pipeline": spec.get("pipeline"),
            "metric_versions": spec.get("metric_versions"),
            "price": spec.get("price"),
            "token_assumption": spec.get("token_assumption"),
        }
    )


def validate_strategy(
    spec: Mapping[str, Any],
    *,
    strategy_id: str | None = None,
    source: str = "config",
) -> StrategyDefinition:
    """Validate a strategy definition, raising 400 ``invalid_strategy``."""
    if not isinstance(spec, Mapping):
        raise _invalid("strategy definition must be an object")
    unknown_fields = sorted(set(spec) - _STRATEGY_FIELDS)
    if unknown_fields:
        raise _invalid(f"unsupported strategy field: {unknown_fields[0]!r}")
    raw_id = strategy_id if strategy_id is not None else spec.get("id")
    if raw_id is not None and (not isinstance(raw_id, str) or not raw_id):
        raise _invalid("strategy id must be a non-empty string")
    resolved_id = raw_id if isinstance(raw_id, str) else ""

    raw_kind = spec.get("type", spec.get("strategy", spec.get("kind")))
    if raw_kind is None and spec.get("schema") in {STRATEGY_SCHEMA_VERSION, None}:
        raw_kind = "custom" if ("pipeline" in spec or "steps" in spec or "sort" in spec) else None
    if raw_kind == STRATEGY_SCHEMA_VERSION:
        raw_kind = "custom"
    if raw_kind not in {"ordered", "cheapest", "highest_quality", "custom"}:
        raise _invalid(f"unsupported strategy type: {raw_kind!r}")
    kind: StrategyKind = raw_kind  # type: ignore[assignment]

    schema_raw = spec.get("schema", spec.get("version", STRATEGY_SCHEMA_VERSION))
    if schema_raw != STRATEGY_SCHEMA_VERSION:
        raise _invalid(
            f"unsupported strategy schema: {schema_raw!r}; expected {STRATEGY_SCHEMA_VERSION}"
        )

    pipeline = _pipeline_from_spec(spec, kind)
    for step in pipeline:
        if step.kind == "sort" and not (SORT_MIN_FACTS <= len(step.sort) <= SORT_MAX_FACTS):
            raise _invalid(f"strategy sort must contain {SORT_MIN_FACTS}-{SORT_MAX_FACTS} facts")
    metric_versions = _parse_metric_versions(spec.get("metric_versions"))
    used = _facts_used(pipeline)
    if kind != "custom":
        for fact in used:
            if fact in BENCHMARK_FACTS and fact not in metric_versions:
                metric_versions[fact] = DEFAULT_METRIC_VERSIONS[fact]
    missing_versions = sorted(
        fact for fact in used if fact in BENCHMARK_FACTS and fact not in metric_versions
    )
    if missing_versions:
        raise _invalid(
            "strategy metric_versions must declare benchmark-backed facts: "
            + ", ".join(missing_versions)
        )
    if kind == "custom" and not resolved_id:
        resolved_id = f"strategy-{sha256_hex(spec)[:12]}"
    input_weight, output_weight = _parse_price_weights(spec)
    input_tokens, output_tokens = _parse_token_assumption(spec)

    normalised = {
        "schema": STRATEGY_SCHEMA_VERSION,
        "type": kind,
        "pipeline": [step.to_dict() for step in pipeline],
        "metric_versions": metric_versions,
        "price": {"input_weight": input_weight, "output_weight": output_weight},
        "token_assumption": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        },
    }
    return StrategyDefinition(
        id=resolved_id,
        kind=kind,
        schema_version=STRATEGY_SCHEMA_VERSION,
        digest=sha256_hex(normalised),
        metric_versions=metric_versions,
        pipeline=pipeline,
        input_weight=input_weight,
        output_weight=output_weight,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        source=source,
    )


def _builtin_specs() -> dict[str, dict[str, Any]]:
    return {
        "ordered": {
            "id": "ordered",
            "type": "ordered",
            "metric_versions": {},
        },
        "cheapest": {
            "id": "cheapest",
            "type": "cheapest",
            "metric_versions": {"cost-per-task": DEFAULT_METRIC_VERSIONS["cost-per-task"]},
        },
        "highest_quality": {
            "id": "highest_quality",
            "type": "highest_quality",
            "metric_versions": {"intelligence": DEFAULT_METRIC_VERSIONS["intelligence"]},
        },
    }


def builtin_strategies() -> dict[str, StrategyDefinition]:
    return {
        name: validate_strategy(spec, strategy_id=name, source="builtin")
        for name, spec in _builtin_specs().items()
    }


def strategy_metric_version(
    strategy: StrategyDefinition, fact: str, fallback: str | None = None
) -> str:
    if fact in strategy.metric_versions:
        return strategy.metric_versions[fact]
    if fallback:
        return fallback
    return DEFAULT_METRIC_VERSIONS.get(fact, "v1")


def _condition_matches(value: float, op: str, threshold: float) -> bool:
    if op == ">=":
        return value >= threshold
    if op == "<=":
        return value <= threshold
    if op == ">":
        return value > threshold
    if op == "<":
        return value < threshold
    return False


def _evaluate_filter(node: FilterNode, facts: Mapping[str, float | None]) -> dict[str, Any] | None:
    if node.op == "and":
        for child in node.children:
            reason = _evaluate_filter(child, facts)
            if reason is not None:
                return reason
        return None
    assert node.fact is not None and node.value is not None
    actual = facts.get(node.fact)
    if actual is None:
        return {
            "code": "missing_fact",
            "fact": node.fact,
            "reason": f"missing fact: {node.fact}",
            "value": None,
        }
    if not _condition_matches(actual, node.op, node.value):
        return {
            "code": "filter_failed",
            "fact": node.fact,
            "op": node.op,
            "expected": node.value,
            "reason": f"{node.fact} ({actual}) does not satisfy {node.op} {node.value}",
            "value": actual,
        }
    return None


def evaluate_member(
    strategy: StrategyDefinition,
    facts: Mapping[str, float | None],
) -> CandidateDecision:
    """Apply ``strategy``'s filters and sort keys to one member's facts."""
    if strategy.kind == "ordered":
        return CandidateDecision(eligible=True)
    seen_facts: set[str] = set()
    for step in strategy.pipeline:
        if step.kind == "filter":
            assert step.condition is not None
            reason = _evaluate_filter(step.condition, facts)
            if reason is not None:
                return CandidateDecision(eligible=False, reason=reason)
        else:
            sort_values: list[float] = []
            for key in step.sort:
                value = facts.get(key.fact)
                if value is None:
                    return CandidateDecision(
                        eligible=False,
                        reason={
                            "code": "missing_fact",
                            "fact": key.fact,
                            "reason": f"missing fact: {key.fact}",
                            "value": None,
                        },
                    )
                seen_facts.add(key.fact)
                sort_values.append(value if key.order == "asc" else -value)
            return CandidateDecision(eligible=True, sort_values=tuple(sort_values))
    return CandidateDecision(eligible=True)
