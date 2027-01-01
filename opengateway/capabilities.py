"""Per-model and per-provider capability metadata (ADR-004 §4).

Capabilities describe what a selected model/provider route can honour
for the OpenAI Chat Completions dialect: tools, structured output,
reasoning controls, images/files, web search, streaming and context
limits. Fidelity negotiation (:mod:`opengateway.fidelity`) reads this
table before provider dispatch; routing and discovery can reuse the
same lookup.

Built-in profiles cover the shipped OpenAI-compatible and Anthropic
adapters. A ``ROUTES_JSON`` rule can override individual fields via its
``capabilities`` object so custom adapters or model variants can declare
their real limits:

```json
{"model": "local-writer", "primary": "my.provider",
 "capabilities": {"tools": false, "structured_output": false}}
```
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from opengateway.config import get_settings

OPENAI_MODULE = "opengateway.providers.openai"
ANTHROPIC_MODULE = "opengateway.providers.anthropic"


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    """Capabilities of one model/provider route for Chat Completions."""

    tools: bool = True
    structured_output: bool = True
    reasoning: bool = False
    images: bool = True
    files: bool = False
    web_search: bool = False
    streaming: bool = True
    context_window: int | None = 128_000
    max_output_tokens: int | None = 16_384


# OpenAI-compatible base profile. Newer gpt-4o/4.1/5 and o-series models
# support JSON schema output and vision; legacy gpt-4/gpt-3.5 are
# narrowed below. Reasoning controls are enabled only for o-series and
# gpt-5, and web search only for search-preview models.
_OPENAI_DEFAULT = ModelCapabilities(
    tools=True,
    structured_output=True,
    reasoning=False,
    images=True,
    files=False,
    web_search=False,
    streaming=True,
    context_window=128_000,
    max_output_tokens=16_384,
)

# Anthropic's compatibility endpoint does not accept OpenAI's
# ``response_format`` field, so structured output is not advertised.
# Newer Claude models support reasoning controls through the gateway.
_ANTHROPIC_DEFAULT = ModelCapabilities(
    tools=True,
    structured_output=False,
    reasoning=False,
    images=True,
    files=True,
    web_search=False,
    streaming=True,
    context_window=200_000,
    max_output_tokens=8_192,
)

# Custom/unknown adapters are treated permissively so adding a provider
# does not break existing requests. Routes can narrow them explicitly.
_UNKNOWN_PROVIDER_DEFAULT = ModelCapabilities(
    tools=True,
    structured_output=True,
    reasoning=True,
    images=True,
    files=True,
    web_search=True,
    streaming=True,
    context_window=None,
    max_output_tokens=None,
)


def _model_name(model: str) -> str:
    """Lowercase model name without a leading ``provider/`` prefix."""
    return model.rsplit("/", 1)[-1].lower()


def _openai_capabilities(model: str) -> ModelCapabilities:
    name = _model_name(model)
    capabilities = _OPENAI_DEFAULT

    # Legacy GPT-4 models (not 4o / 4.1 / 4.5 / turbo / vision) and
    # GPT-3.5 predate JSON-schema output and vision.
    legacy_gpt4 = name.startswith("gpt-4") and not (
        name.startswith("gpt-4o")
        or name.startswith("gpt-4.1")
        or name.startswith("gpt-4.5")
        or "turbo" in name
        or "vision" in name
    )
    if legacy_gpt4:
        capabilities = replace(
            capabilities,
            structured_output=False,
            images=False,
            context_window=8_192,
            max_output_tokens=4_096,
        )
    elif name.startswith("gpt-3.5"):
        capabilities = replace(
            capabilities,
            structured_output=False,
            images=False,
            context_window=16_385,
            max_output_tokens=4_096,
        )

    if name.startswith(("o1", "o3", "o4", "gpt-5")):
        capabilities = replace(
            capabilities,
            reasoning=True,
            context_window=max(capabilities.context_window or 0, 200_000),
            max_output_tokens=max(capabilities.max_output_tokens or 0, 32_768),
        )
    if "search" in name:
        capabilities = replace(capabilities, web_search=True)
    return capabilities


def _anthropic_capabilities(model: str) -> ModelCapabilities:
    name = _model_name(model)
    capabilities = _ANTHROPIC_DEFAULT
    if any(
        marker in name
        for marker in (
            "claude-3-7",
            "claude-4",
            "claude-5",
            "claude-sonnet-4",
            "claude-opus-4",
        )
    ):
        capabilities = replace(capabilities, reasoning=True)
    if "haiku" in name:
        capabilities = replace(capabilities, max_output_tokens=8_192)
    return capabilities


def _apply_route_overrides(base: ModelCapabilities, overrides: dict[str, Any]) -> ModelCapabilities:
    if not overrides:
        return base
    capabilities = base
    bool_fields = (
        "tools",
        "structured_output",
        "reasoning",
        "images",
        "files",
        "web_search",
        "streaming",
    )
    for field in bool_fields:
        if field in overrides and overrides[field] is not None:
            capabilities = replace(capabilities, **{field: bool(overrides[field])})
    if "context_window" in overrides and overrides["context_window"] is not None:
        capabilities = replace(capabilities, context_window=int(overrides["context_window"]))
    if "max_output_tokens" in overrides and overrides["max_output_tokens"] is not None:
        capabilities = replace(capabilities, max_output_tokens=int(overrides["max_output_tokens"]))
    return capabilities


def capabilities_for_targets(
    model: str,
    targets: Any,
    *,
    dialect: str | None = None,
) -> ModelCapabilities:
    """Return the strictest capability intersection across all fallback targets.

    A request negotiated only against the primary provider can forward
    fields a fallback provider cannot honour. Intersecting the targets
    (requiring capability on every target and taking the tightest numeric
    limits) keeps failover requests valid for whichever target serves them.
    """
    capabilities = [
        capabilities_for(model, getattr(target, "module", None), dialect=dialect)
        for target in targets
    ]
    if not capabilities:
        return capabilities_for(model, dialect=dialect)
    if len(capabilities) == 1:
        return capabilities[0]
    booleans = (
        "tools",
        "structured_output",
        "reasoning",
        "images",
        "files",
        "web_search",
        "streaming",
    )
    values: dict[str, Any] = {
        field: all(getattr(cap, field) for cap in capabilities) for field in booleans
    }
    context_values = [cap.context_window for cap in capabilities if cap.context_window is not None]
    max_output_values = [
        cap.max_output_tokens for cap in capabilities if cap.max_output_tokens is not None
    ]
    values["context_window"] = min(context_values) if context_values else None
    values["max_output_tokens"] = min(max_output_values) if max_output_values else None
    return ModelCapabilities(**values)


def capabilities_for(
    model: str,
    provider_module: str | None = None,
    *,
    dialect: str | None = None,
) -> ModelCapabilities:
    """Return capabilities for ``model`` on ``provider_module``.

    ``provider_module`` is resolved from the routing table when omitted.
    A matching ``ROUTES_JSON`` rule's ``capabilities`` object overrides
    the built-in profile field by field. ``dialect`` is accepted so
    per-dialect capability metadata can narrow future routes; the shipped
    adapters expose the same provider-side capabilities for every client
    dialect and the translation layer maps dialect fields onto them.
    """
    provider = provider_module
    if provider is None:
        from opengateway.mojo_bridge.routing import resolve_route

        _rule, provider = resolve_route(model)

    if provider == OPENAI_MODULE:
        capabilities = _openai_capabilities(model)
    elif provider == ANTHROPIC_MODULE:
        capabilities = _anthropic_capabilities(model)
    else:
        capabilities = _UNKNOWN_PROVIDER_DEFAULT

    for rule in get_settings().routes:
        if rule.model == model:
            capabilities = _apply_route_overrides(capabilities, rule.capabilities)
            break
    return capabilities
