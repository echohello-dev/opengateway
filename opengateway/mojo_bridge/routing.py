"""Routing layer for the Mojo bridge (issues #4, #132, #133).

Pure helpers shared by the streaming and non-streaming paths:

1. ``resolve_route``: legacy compatibility helper returning a ``RouteRule``
   and primary provider module for a model. Delegates to the model catalogue
   for canonical IDs, legacy aliases and ``MODELS_JSON`` routes.
2. ``resolve_model`` (in ``opengateway.catalogue``): canonical resolution of a
   request model to an ordered provider list, including request provider
   controls.
3. ``estimate_request_cost_usd``: best-effort upper bound on request cost for
   the per-key ``max_cost_usd`` cap.
4. ``chat_with_fallback`` / ``chat_stream_with_fallback``: try providers in
   order, retrying retryable failures across the configured list. Streaming
   falls back only before the first frame is queued.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Sequence
from typing import Any

import httpx

from opengateway.catalogue import (
    PREFIX_TO_MODULE,
    ProviderTarget,
    build_catalogue,
    module_for_provider,
    order_route_offers,
    prefix_to_module,
    provider_id_for,
    provider_requires_key,
    resolve_provider_api_key_for_module,
    resolve_provider_base_url_for_module,
)
from opengateway.config import RouteRule, get_settings
from opengateway.errors import ProviderNotConfiguredError
from opengateway.providers.base import BaseProvider

logger = logging.getLogger("opengateway.mojo_bridge.routing")

_OpenAIEnvelope = dict[str, Any]


# Conservative average-chars-per-token for OpenAI-compatible tokenisers.
# Used for the prompt-cost estimate; over-estimation is the safe bias
# for a cap.
_CHARS_PER_TOKEN = 4

# Kept for the streaming preflight/legacy helpers.
_PROVIDER_MODULE_TO_SETTINGS_API_KEY = {
    "opengateway.providers.openai": "openai_api_key",
    "opengateway.providers.anthropic": "anthropic_api_key",
}

_PROVIDER_MODULE_TO_SETTINGS_BASE_URL = {
    "opengateway.providers.openai": "openai_base_url",
    "opengateway.providers.anthropic": "anthropic_base_url",
}

_PREFIX_TO_MODULE = PREFIX_TO_MODULE


def resolve_provider_module(model: str) -> str:
    """Return the provider module for ``model``, or ``""`` when nothing matches."""
    if not isinstance(model, str) or not model:
        return ""
    try:
        _rule, module = resolve_route(model)
    except Exception:
        return ""
    return module


def resolve_route(model: str, default_module: str = "") -> tuple[RouteRule | None, str]:
    """Return the ``RouteRule`` for ``model`` (or ``None``) and provider module.

    Legacy ``ROUTES_JSON`` exact rules win first, preserving pre-#132
    behaviour. Catalogue entries built from ``ROUTES_JSON`` / ``MODELS_JSON``
    resolve canonical IDs and aliases; built-in/prefix models keep the legacy
    ``(None, module)`` shape so the dollar cap is skipped when no explicit
    pricing rule exists.
    """
    settings = get_settings()
    catalogue = build_catalogue(settings)
    for rule in settings.routes:
        if rule.model == model:
            provider = provider_id_for(rule.primary)
            spec = catalogue.providers.get(provider)
            module = spec.module if spec is not None else module_for_provider(rule.primary)
            return rule, module

    entry = catalogue.find(model)
    if entry is not None:
        route = entry.routes.get("openai")
        if route is not None:
            ordered, _override = order_route_offers(entry, route, "openai")
            active = [offer for offer in ordered if offer.enabled]
            first = active[0] if active else None
            if entry.legacy_rule is not None and first is not None:
                return entry.legacy_rule, first.module
            if entry.source in {"models", "alias"} and first is not None:
                input_price = route.input_price_per_1k
                if input_price is None:
                    input_price = first.input_price_per_1k or 0.0
                output_price = route.output_price_per_1k
                if output_price is None:
                    output_price = first.output_price_per_1k or 0.0
                fallback = active[1].provider if len(active) > 1 else None
                constructed = RouteRule(
                    model=model,
                    primary=first.provider,
                    fallback=fallback,
                    input_price_per_1k=input_price,
                    output_price_per_1k=output_price,
                    max_output_tokens=route.max_output_tokens,
                )
                return constructed, first.module

    if default_module:
        return None, default_module
    return None, prefix_to_module(model)


def _module_name_for(provider: str) -> str:
    """Translate a short provider name into a fully-qualified module path."""
    return module_for_provider(provider)


def _prefix_to_module(model: str) -> str:
    return prefix_to_module(model)


def resolve_provider_api_key(provider_module: str) -> str | None:
    """Return the configured API key for ``provider_module``, or ``None``."""
    return resolve_provider_api_key_for_module(provider_module)


def resolve_provider_base_url(provider_module: str) -> str | None:
    """Return the configured base URL override for ``provider_module``."""
    return resolve_provider_base_url_for_module(provider_module)


def estimate_request_cost_usd(rule: RouteRule, body: dict[str, Any]) -> float:
    """Upper-bound estimate of the upstream dollar cost for ``body``."""
    try:
        prompt_chars = len(json.dumps(body.get("messages", []), default=str))
    except (TypeError, ValueError):
        prompt_chars = 0
    prompt_tokens = max(1, prompt_chars // _CHARS_PER_TOKEN)

    max_completion = body.get("max_tokens")
    if max_completion is None:
        max_completion = rule.max_output_tokens
    if max_completion is None:
        max_completion = 4096

    prompt_cost = (prompt_tokens / 1000.0) * rule.input_price_per_1k
    output_cost = (int(max_completion) / 1000.0) * rule.output_price_per_1k
    return prompt_cost + output_cost


def is_retryable_error(exc: BaseException) -> bool:
    """True for failures where retrying another provider is likely to succeed."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status >= 500 or status == 429
    return isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            ConnectionError,
        ),
    )


# ── Fallback orchestration ────────────────────────────────────────────────


class _RetryableError(RuntimeError):
    """Internal signal: a provider call failed with a retryable error."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


def _provider_call_kwargs(provider_module: str, body: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve the API key + base URL for ``provider_module``.

    Only enforces "API key configured" for modules that require a key
    (built-in keyed adapters or ``PROVIDERS_JSON`` custom entries with
    ``requires_key: true``).
    """
    api_key = resolve_provider_api_key(provider_module)
    if not api_key and provider_requires_key(provider_module):
        raise ProviderNotConfiguredError(provider_module)
    return api_key or "", resolve_provider_base_url(provider_module)


async def _close_provider(provider: Any) -> None:
    close = getattr(provider, "close", None)
    if close is not None:
        await close()


async def _provider_chat(provider_module: str, body: dict[str, Any]) -> _OpenAIEnvelope:
    """Run a single non-streaming provider call."""
    from opengateway.mojo_bridge.chat import (
        _load_provider_class,
        _to_chat_request,
        _to_openai_response,
    )

    api_key, base_url = _provider_call_kwargs(provider_module, body)
    provider_cls = _load_provider_class(provider_module)
    provider = provider_cls(api_key=api_key, base_url=base_url)
    try:
        request = _to_chat_request(body)
        response = await provider.chat(request)
    except Exception as exc:
        if is_retryable_error(exc):
            raise _RetryableError(exc) from exc
        if isinstance(exc, httpx.HTTPStatusError):
            raise RuntimeError(
                f"upstream provider {provider_module} returned {exc.response.status_code}"
            ) from exc
        raise
    finally:
        await _close_provider(provider)

    return _to_openai_response(response)


def _targets_from_legacy(
    body: dict[str, Any], primary_module: str, fallback_module: str | None
) -> tuple[ProviderTarget, ...]:
    model = str(body.get("model", ""))
    targets = [
        ProviderTarget(
            provider=provider_id_for(primary_module),
            module=primary_module,
            upstream_model=model,
        )
    ]
    if fallback_module:
        targets.append(
            ProviderTarget(
                provider=provider_id_for(fallback_module),
                module=fallback_module,
                upstream_model=model,
            )
        )
    return tuple(targets)


def _body_for_target(body: dict[str, Any], target: ProviderTarget) -> dict[str, Any]:
    if body.get("model") == target.upstream_model:
        return body
    copy = dict(body)
    copy["model"] = target.upstream_model
    return copy


def _rewrite_stream_chunk_model(chunk: str, requested_model: str) -> str:
    """Echo the caller's model ID in a streaming JSON chunk when needed."""
    if not requested_model or '"model"' not in chunk:
        return chunk
    try:
        payload = json.loads(chunk)
    except (json.JSONDecodeError, TypeError):
        return chunk
    if not isinstance(payload, dict) or payload.get("model") == requested_model:
        return chunk
    if "model" not in payload:
        return chunk
    payload["model"] = requested_model
    return json.dumps(payload, separators=(",", ":"))


async def chat_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    providers: Sequence[ProviderTarget] | None = None,
) -> tuple[_OpenAIEnvelope, str]:
    """Run providers in order, falling back once per retryable failure.

    Returns ``(openai_envelope, used_module)``. The response ``model`` is
    always the caller's model ID (ADR-006), while each provider receives its
    own upstream model name.
    """
    targets = (
        tuple(providers)
        if providers
        else _targets_from_legacy(body, primary_module, fallback_module)
    )
    requested = str(body.get("model", ""))
    first = targets[0]
    try:
        result = await _provider_chat(first.module, _body_for_target(body, first))
        if requested:
            result["model"] = requested
        return result, first.module
    except _RetryableError as primary_exc:
        if len(targets) == 1:
            raise _provider_failure(first.module, primary_exc.original) from primary_exc.original
        last_failure: tuple[str, BaseException] = (first.module, primary_exc.original)
        for target in targets[1:]:
            logger.info(
                "provider failed; retrying on next provider",
                extra={"failed": first.module, "next": target.module},
                exc_info=primary_exc.original,
            )
            try:
                result = await _provider_chat(target.module, _body_for_target(body, target))
                if requested:
                    result["model"] = requested
                return result, target.module
            except ProviderNotConfiguredError as missing_key:
                failure = _provider_failure(target.module, missing_key)
                raise failure from primary_exc.original
            except _RetryableError as fallback_exc:
                last_failure = (target.module, fallback_exc.original)
                continue
        module, original = last_failure
        raise _provider_failure(module, original) from primary_exc.original


def _provider_failure(provider_module: str, exc: BaseException) -> RuntimeError:
    """Build the ``RuntimeError`` the bridge maps to 502."""
    return RuntimeError(f"upstream provider {provider_module} failed: {exc!r}")


# ── Streaming variant (pre-first-frame fallback only) ─────────────────────


class StreamFallbackError(Exception):
    """Raised when a provider streaming call fails before any frame is queued."""

    def __init__(self, original: BaseException, *, on_fallback: bool) -> None:
        super().__init__(str(original))
        self.original = original
        self.on_fallback = on_fallback


async def chat_stream_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    cancel: Any,
    providers: Sequence[ProviderTarget] | None = None,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames from providers in order before the first frame only."""
    from opengateway.mojo_bridge.chat import _to_chat_request

    targets = (
        tuple(providers)
        if providers
        else _targets_from_legacy(body, primary_module, fallback_module)
    )
    requested = str(body.get("model", ""))
    last_error: BaseException | None = None
    for index, target in enumerate(targets):
        on_fallback = index > 0
        started = False
        provider_iter: AsyncGenerator[str, None] | None = None
        try:
            provider = _instantiate_provider(target.module, _body_for_target(body, target))
        except Exception as exc:
            if index == 0:
                from opengateway.errors import (
                    ProviderAdapterMissingError,
                    ProviderNotConfiguredError,
                )

                if isinstance(exc, (ProviderAdapterMissingError, ProviderNotConfiguredError)):
                    raise
                raise StreamFallbackError(exc, on_fallback=False) from exc
            raise StreamFallbackError(exc, on_fallback=True) from (last_error or exc)
        try:
            request = _to_chat_request(_body_for_target(body, target), stream=True)
            provider_iter = provider.chat_stream(request)
            first = await _anext_or_none(provider_iter)
            if first is None:
                return
            started = True
            yield _rewrite_stream_chunk_model(first, requested)
            if cancel.is_set():
                return
            async for chunk in provider_iter:
                if cancel.is_set():
                    return
                yield _rewrite_stream_chunk_model(chunk, requested)
            return
        except Exception as exc:
            if started or not is_retryable_error(exc):
                raise StreamFallbackError(exc, on_fallback=on_fallback) from exc
            last_error = exc
            if index + 1 < len(targets):
                logger.info(
                    "streaming provider failed before first frame",
                    extra={"provider": target.module, "next": targets[index + 1].module},
                    exc_info=exc,
                )
        finally:
            if provider_iter is not None:
                await provider_iter.aclose()
            await _close_provider(provider)
    raise StreamFallbackError(
        last_error or RuntimeError("primary failed"),
        on_fallback=len(targets) > 1,
    )


def _instantiate_provider(provider_module: str, body: dict[str, Any]) -> BaseProvider:
    from opengateway.mojo_bridge.chat import _load_provider_class

    api_key, base_url = _provider_call_kwargs(provider_module, body)
    provider_cls = _load_provider_class(provider_module)
    instance: BaseProvider = provider_cls(api_key=api_key, base_url=base_url)
    return instance


async def _anext_or_none(iterator: AsyncGenerator[str, None]) -> str | None:
    """Pull the first item from ``iterator``; return ``None`` if exhausted."""
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return None
