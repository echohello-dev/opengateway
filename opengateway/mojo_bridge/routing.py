"""Routing layer for the Mojo bridge (issue #4).

Two responsibilities, both pure helpers so the bridge stays symmetric
between the streaming and non-streaming paths:

1. ``resolve_route``: look up the ``RouteRule`` for a model. Returns
   ``None`` when the model has no explicit rule; the bridge then falls
   back to the legacy prefix-based provider selection.
2. ``estimate_request_cost_usd``: best-effort upper bound on what this
   request will cost upstream. Drives the per-key ``max_cost_usd`` cap.
3. ``chat_with_fallback``: try the primary provider, and on a retryable
   failure (5xx / 429 / connection or timeout error) try a configured
   fallback provider exactly once. Streaming variant falls back only
   before the first frame is queued (mid-stream fallback would violate
   the SSE client contract).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import Any

import httpx

from opengateway.catalogue import (
    PREFIX_TO_MODULE,
    ProviderTarget,
    get_catalogue,
    order_route_offers,
    prefix_to_module,
    provider_id_for,
)
from opengateway.config import RouteRule, get_settings, output_token_limit
from opengateway.errors import ProviderNotConfiguredError, UpstreamError, upstream_error_code
from opengateway.failover import (
    CONTINUATION_MAX_RETRIES,
    attempt_failure_class,
    classify_failure,
    effective_targets,
    is_continuation_request,
    is_fallback_error,
    validate_max_attempts,
)
from opengateway.health import (
    classify_failure_attribution,
    deployment_key,
    get_health_tracker,
)
from opengateway.hotpath import hotpath_generation
from opengateway.providers.base import BaseProvider
from opengateway.providers.registry import HOSTED_BASE_URLS, hosted_name
from opengateway.retry import (
    RetryController,
    RetryPlan,
    RetryPolicy,
    parse_retry_after,
    wait_for_retry,
)

logger = logging.getLogger("opengateway.mojo_bridge.routing")

_OpenAIEnvelope = dict[str, Any]


# Conservative average-chars-per-token for OpenAI-compatible tokenisers.
# Used for the prompt-cost estimate; over-estimation is the safe bias
# for a cap.
_CHARS_PER_TOKEN = 4


# Provider module name → settings field name. Keep this table small:
# adding a provider means adding both a key here and a row to the
# default ``_PREFIX_ROUTE`` fallback.
_PROVIDER_MODULE_TO_SETTINGS_API_KEY = {
    "opengateway.providers.openai": "openai_api_key",
    "opengateway.providers.anthropic": "anthropic_api_key",
}

_PROVIDER_MODULE_TO_SETTINGS_BASE_URL = {
    "opengateway.providers.openai": "openai_base_url",
    "opengateway.providers.anthropic": "anthropic_base_url",
}

# Legacy prefix-based fallback when ``settings.routes`` is empty.
# Single source is ``opengateway/catalogue.py::PREFIX_TO_MODULE``. Mojo
# delegates model routing to this Python bridge; the Mojo layer owns HTTP
# routing (``opengateway/mojo/routes.mojo``). Drift between the bridge and
# the catalogue prefix table is guarded by
# ``tests/test_mojo_bridge.py::test_routing_rules_match_bridge_prefix_table``.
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


_ROUTE_CACHE_LOCK = threading.Lock()
_ROUTE_CACHE: dict[tuple[str, str, int, int], tuple[Any, tuple[RouteRule | None, str]]] = {}
_ROUTE_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def route_cache_info() -> dict[str, int]:
    with _ROUTE_CACHE_LOCK:
        return {
            "entries": len(_ROUTE_CACHE),
            "hits": _ROUTE_CACHE_STATS["hits"],
            "misses": _ROUTE_CACHE_STATS["misses"],
        }


def reset_route_cache() -> None:
    with _ROUTE_CACHE_LOCK:
        _ROUTE_CACHE.clear()
        _ROUTE_CACHE_STATS["hits"] = 0
        _ROUTE_CACHE_STATS["misses"] = 0


def resolve_route(model: str, default_module: str = "") -> tuple[RouteRule | None, str]:
    """Return the ``RouteRule`` for ``model`` (or ``None``) and provider module.

    Legacy ``ROUTES_JSON`` exact rules win first. Catalogue entries built
    from ``ROUTES_JSON`` / ``MODELS_JSON`` resolve canonical IDs and aliases;
    built-in/prefix models keep the legacy ``(None, module)`` shape so the
    dollar cap is skipped when no explicit pricing rule exists.

    Resolution is cached per process keyed by model/default module, settings
    object identity and the hot-path generation.
    """
    settings = get_settings()
    cache_key = (
        model if isinstance(model, str) else str(model),
        default_module,
        id(settings),
        hotpath_generation(),
    )
    with _ROUTE_CACHE_LOCK:
        cached = _ROUTE_CACHE.get(cache_key)
        if cached is not None and cached[0] is settings:
            _ROUTE_CACHE_STATS["hits"] += 1
            return cached[1]
    result = _resolve_route_uncached(model, default_module, settings)
    with _ROUTE_CACHE_LOCK:
        if len(_ROUTE_CACHE) >= 2048:
            _ROUTE_CACHE.clear()
        _ROUTE_CACHE[cache_key] = (settings, result)
        _ROUTE_CACHE_STATS["misses"] += 1
    return result


def _resolve_route_uncached(
    model: str, default_module: str, settings: Any
) -> tuple[RouteRule | None, str]:
    catalogue = get_catalogue(settings)
    try:
        from opengateway.routers import evaluate_router, lookup_router

        router = lookup_router(model, settings=settings)
    except Exception:
        router = None
    if router is not None:
        if not router.enabled:
            return None, ""
        try:
            evaluation = evaluate_router(
                router.id,
                dialect="openai",
                settings=settings,
                catalogue=catalogue,
            )
        except Exception:
            return None, ""
        if not evaluation.ranked:
            return None, ""
        selected = evaluation.ranked[0]
        offer = selected.representative_offer
        route = selected.entry.routes.get("openai")
        input_price = route.input_price_per_1k if route is not None else None
        if input_price is None:
            input_price = offer.input_price_per_1k or 0.0
        output_price = route.output_price_per_1k if route is not None else None
        if output_price is None:
            output_price = offer.output_price_per_1k or 0.0
        fallback: str | None = None
        if len(selected.offers) > 1:
            fallback = selected.offers[1].provider
        elif len(evaluation.ranked) > 1:
            fallback = evaluation.ranked[1].representative_offer.provider
        constructed = RouteRule(
            model=model,
            primary=offer.provider,
            fallback=fallback,
            input_price_per_1k=input_price,
            output_price_per_1k=output_price,
            max_output_tokens=route.max_output_tokens if route is not None else None,
        )
        return constructed, offer.module

    for rule in settings.routes:
        if rule.model == model:
            provider = provider_id_for(rule.primary)
            spec = catalogue.providers.get(provider)
            module = spec.module if spec is not None else _module_name_for(rule.primary)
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
    return None, _prefix_to_module(model)


def _module_name_for(provider: str) -> str:
    """Translate a ``RouteRule.primary`` / ``fallback`` short name into a
    fully-qualified module path. ``openai`` → ``opengateway.providers.openai``,
    ``anthropic`` → ``opengateway.providers.anthropic``. Unknown names
    pass through as ``opengateway.providers.<name>`` so custom adapters
    registered under ``opengateway/providers/`` work without an explicit
    mapping here.
    """
    if "." in provider:
        return provider
    return f"opengateway.providers.{provider}"


def _prefix_to_module(model: str) -> str:
    return prefix_to_module(model)


def requires_api_key(provider_module: str) -> bool:
    return (
        provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY
        or hosted_name(provider_module) is not None
    )


def _hosted_entry(provider_module: str) -> tuple[str | None, str | None]:
    name = hosted_name(provider_module)
    if name is None:
        return None, None
    entry = get_settings().hosted_providers.get(name)
    if entry is None:
        return None, HOSTED_BASE_URLS.get(name)
    api_key = entry.api_key.get_secret_value().strip() or None
    base_url = str(entry.base_url).rstrip("/") if entry.base_url else HOSTED_BASE_URLS.get(name)
    return api_key, base_url


def resolve_provider_api_key(
    provider_module: str, *, workspace_id: str | None = None
) -> str | None:
    """Return the configured API key for ``provider_module``, or ``None``.

    Uses the credential store precedence (workload identity > key pool >
    stored credential > environment), without consuming a rotate-pool
    cursor or advancing health state. Hosted providers fall back to
    ``HOSTED_PROVIDERS`` entries.
    """
    from opengateway.credentials.service import get_credential_service

    service = get_credential_service()
    dispatch = service.resolve_provider_credential(
        provider_module,
        workspace_id=workspace_id,
        advance=False,
    )
    if dispatch is not None:
        return dispatch.api_key
    if hosted_name(provider_module) is not None:
        api_key, _base_url = _hosted_entry(provider_module)
        return api_key
    from opengateway.catalogue import configured_api_key_for_module

    return configured_api_key_for_module(provider_module)


def resolve_provider_base_url(provider_module: str) -> str | None:
    """Return the configured base URL override for ``provider_module``."""
    if hosted_name(provider_module) is not None:
        _api_key, base_url = _hosted_entry(provider_module)
        return base_url
    from opengateway.credentials.service import get_credential_service

    service = get_credential_service()
    provider = provider_module.rsplit(".", 1)[-1]
    return service._base_url_for(provider_module, provider)


def _provider_requires_credential(provider_module: str) -> bool:
    if provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY:
        return True
    if hosted_name(provider_module) is not None:
        return True
    try:
        from opengateway.catalogue import provider_requires_key

        if provider_requires_key(provider_module):
            return True
    except Exception:
        pass
    from opengateway.credentials.service import get_credential_service

    service = get_credential_service()
    provider = provider_module.rsplit(".", 1)[-1]
    try:
        if service.find_pool(provider) is not None:
            return True
        return service._principal_for(provider) is not None
    except Exception:
        return False


def preflight_provider_credential(
    provider_module: str, *, workspace_id: str | None = None
) -> str | None:
    from opengateway.credentials.service import get_credential_service

    result = get_credential_service().preflight_provider_credential(
        provider_module, workspace_id=workspace_id
    )
    if result is not None:
        return result
    if hosted_name(provider_module) is not None:
        return resolve_provider_api_key(provider_module, workspace_id=workspace_id)
    try:
        from opengateway.catalogue import (
            configured_api_key_for_module,
            provider_requires_key,
        )

        if provider_requires_key(provider_module):
            return configured_api_key_for_module(provider_module)
    except Exception:
        pass
    return None


def is_credential_failure(exc: BaseException) -> bool:
    """True when a provider failure should cool a key-pool entry.

    Covers authentication/quota answers (401, 403, 429), 5xx, and
    transport-level connection/timeout failures. A malformed request
    (400/404/422) does not blame the credential.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status in (401, 403, 429) or status >= 500
    return is_retryable_error(exc)


def _prompt_tokens(body: dict[str, Any]) -> int:
    """Upper bound on prompt tokens from the JSON length of ``messages``."""
    try:
        prompt_chars = len(json.dumps(body.get("messages", []), default=str))
    except (TypeError, ValueError):
        prompt_chars = 0
    return max(1, prompt_chars // _CHARS_PER_TOKEN)


def _completion_ceiling(rule: RouteRule | None, body: dict[str, Any]) -> int:
    """Worst-case completion tokens for a cap.

    Both ``max_tokens`` and ``max_completion_tokens`` count. When a client
    sends both, the larger is reserved, since providers differ on which one
    wins. With neither, the limit is :func:`output_token_limit`.
    """
    requested = [
        limit
        for key in ("max_tokens", "max_completion_tokens")
        if (limit := _as_int(body.get(key))) is not None
    ]
    if requested:
        return max(requested)
    return int(str(output_token_limit(rule)))


def _as_int(value: Any) -> int | None:
    """A client limit as an int. Anything else is left for the provider to reject."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def estimate_request_tokens(rule: RouteRule | None, body: dict[str, Any]) -> int:
    """Upper-bound token reservation for a per-key TPM check.

    Prompt tokens use the same characters-per-token estimate as the
    cost cap. Completion tokens use :func:`_completion_ceiling`. The
    reservation is spent when the request is admitted. Actual usage is
    not added on top.
    """
    return _prompt_tokens(body) + _completion_ceiling(rule, body)


def estimate_request_cost_usd(rule: RouteRule, body: dict[str, Any]) -> float:
    """Upper-bound estimate of the upstream dollar cost for ``body``.

    Inputs are estimated by JSON-serialising the messages and dividing
    by ``_CHARS_PER_TOKEN``; outputs are bounded by either the
    request's ``max_tokens`` / ``max_completion_tokens`` (when present)
    or the rule's ``max_output_tokens`` (when set). Worst-case is the
    right bias for a cost cap.
    """
    prompt_tokens = _prompt_tokens(body)
    max_completion = _completion_ceiling(rule, body)
    prompt_cost = (prompt_tokens / 1000.0) * rule.input_price_per_1k
    output_cost = (max_completion / 1000.0) * rule.output_price_per_1k
    return prompt_cost + output_cost


def is_retryable_error(exc: BaseException) -> bool:
    """True when ``exc`` is one of the ADR-007 fallback failure classes.

    Classification is structured only (exception type, HTTP status,
    structured upstream error code/type), never message text.
    """
    return is_fallback_error(exc)


# ── Fallback orchestration ────────────────────────────────────────────────


class _RetryableError(RuntimeError):
    """Internal signal: a provider call failed with a retryable error.

    Raised by the chat helpers in this module when ``chat_with_fallback``
    should swap to the configured fallback provider. Carries the original
    exception so the bridge can surface it when both providers fail.
    """

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


def _resolve_dispatch(
    provider_module: str,
    workspace_id: str | None = None,
    affinity_key: str | None = None,
) -> Any:
    """Resolve dispatch credentials, enforcing missing-key rules.

    Returns a ``ResolvedDispatch`` (possibly with an empty key for custom
    test adapters) or raises ``ProviderNotConfiguredError``.
    """
    from opengateway.credentials.service import ResolvedDispatch, get_credential_service

    service = get_credential_service()
    provider = provider_module.rsplit(".", 1)[-1]
    dispatch = service.resolve_provider_credential(
        provider_module,
        workspace_id=workspace_id,
        advance=True,
        affinity_key=affinity_key,
    )
    if dispatch is None:
        if hosted_name(provider_module) is not None:
            hosted_key, hosted_url = _hosted_entry(provider_module)
            if not hosted_key:
                raise ProviderNotConfiguredError(provider_module)
            return ResolvedDispatch(
                api_key=hosted_key,
                base_url=hosted_url,
                source="environment",
            )
        try:
            from opengateway.catalogue import (
                configured_api_key_for_module,
                provider_requires_key,
            )

            catalogue_requires = provider_requires_key(provider_module)
        except Exception:
            catalogue_requires = False
            configured_api_key_for_module = None  # type: ignore[assignment]
        if (
            provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY
            or service.find_pool(provider) is not None
            or catalogue_requires
        ):
            direct = (
                configured_api_key_for_module(provider_module)
                if configured_api_key_for_module is not None
                else None
            )
            if direct:
                return ResolvedDispatch(
                    api_key=direct,
                    base_url=resolve_provider_base_url(provider_module),
                    source="environment",
                )
            raise ProviderNotConfiguredError(provider_module)
        return ResolvedDispatch(
            api_key="",
            base_url=resolve_provider_base_url(provider_module),
            source="unset",
        )
    if hosted_name(provider_module) is not None and dispatch.base_url is None:
        _api_key, hosted_url = _hosted_entry(provider_module)
        if hosted_url:
            from dataclasses import replace

            dispatch = replace(dispatch, base_url=hosted_url)
    return dispatch


def _provider_call_kwargs(
    provider_module: str,
    body: dict[str, Any],
    *,
    workspace_id: str | None = None,
) -> tuple[str, str | None]:
    """Resolve the API key + base URL for ``provider_module``.

    Only enforces "API key configured" for modules with a registered
    key field (``openai``, ``anthropic``) or a configured key pool /
    workload identity principal. Custom adapters and test stubs that
    don't need a real key are passed through; their provider class can
    decide what to do with ``""``.
    """
    dispatch = _resolve_dispatch(provider_module, workspace_id)
    return dispatch.api_key, dispatch.base_url


def _build_provider_instance(
    provider_cls: Any,
    *,
    api_key: str,
    base_url: str | None,
) -> Any:
    """Instantiate a provider with DEFAULT_TIMEOUT, tolerating legacy constructors."""
    try:
        return provider_cls(
            api_key=api_key,
            base_url=base_url,
            timeout=get_settings().default_timeout,
        )
    except TypeError as exc:
        message = str(exc)
        if "timeout" in message and "unexpected keyword" in message:
            return provider_cls(api_key=api_key, base_url=base_url)
        raise


async def _close_provider(provider: Any) -> None:
    """Close ``provider`` when it defines an async ``close`` hook."""
    close = getattr(provider, "close", None)
    if close is not None:
        await close()


async def _provider_chat(
    provider_module: str,
    body: dict[str, Any],
    *,
    workspace_id: str | None = None,
    affinity_key: str | None = None,
) -> _OpenAIEnvelope:
    """Run a single non-streaming provider call, mapping transient
    failures to ``_RetryableError`` so ``chat_with_fallback`` can pick them
    up, and mapping non-retryable upstream HTTP errors to a plain
    ``RuntimeError`` so the bridge surfaces them as 502 (the
    conventional OpenAI-shaped upstream-error code).

    When the provider uses a key pool, a retryable credential failure
    cools the selected entry and retries another healthy entry once
    before surfacing the failure.
    """
    from opengateway.credentials.service import get_credential_service
    from opengateway.mojo_bridge.chat import (
        _load_provider_class,
        _to_chat_request,
        _to_openai_response,
    )

    service = get_credential_service()
    tried: set[str] = set()
    last_exc: BaseException | None = None
    while True:
        try:
            dispatch = _resolve_dispatch(provider_module, workspace_id, affinity_key)
        except ProviderNotConfiguredError:
            if last_exc is not None and is_retryable_error(last_exc):
                raise _RetryableError(last_exc) from last_exc
            raise
        provider_cls = _load_provider_class(provider_module)
        provider = _build_provider_instance(
            provider_cls,
            api_key=dispatch.api_key,
            base_url=dispatch.base_url,
        )
        try:
            request = _to_chat_request(body)
            response = await provider.chat(request)
        except Exception as exc:
            if dispatch.pool_provider and dispatch.pool_entry_id:
                retryable_credential = is_credential_failure(exc)
                service.report_pool_failure(
                    dispatch.pool_provider,
                    dispatch.pool_entry_id,
                    retryable=retryable_credential,
                    affinity_key=affinity_key,
                    workspace_id=workspace_id,
                )
                tried.add(dispatch.pool_entry_id)
                if retryable_credential and service.pool_has_eligible_other(
                    dispatch.pool_provider,
                    workspace_id=workspace_id,
                    exclude_ids=tried,
                ):
                    last_exc = exc
                    continue
            if is_retryable_error(exc):
                raise _RetryableError(exc) from exc
            if isinstance(exc, httpx.HTTPStatusError):
                # Non-retryable upstream HTTP error (4xx other than 429):
                # the bridge should return 502 upstream_error, not 500
                # internal_error, since this is the provider failing, not
                # us.
                raise UpstreamError(
                    f"upstream provider {provider_module} returned {exc.response.status_code}",
                    upstream_error_code(exc),
                ) from exc
            if isinstance(exc, json.JSONDecodeError):
                raise _provider_failure(provider_module, exc) from exc
            raise
        else:
            if dispatch.pool_provider and dispatch.pool_entry_id:
                service.report_pool_success(
                    dispatch.pool_provider,
                    dispatch.pool_entry_id,
                    affinity_key=affinity_key,
                    workspace_id=workspace_id,
                )
            return _to_openai_response(response)
        finally:
            await _close_provider(provider)


def _provider_label(provider_module: str) -> str:
    prefix = "opengateway.providers."
    return provider_module[len(prefix) :] if provider_module.startswith(prefix) else provider_module


def _note_attempt(
    attempts: list[dict[str, Any]] | None,
    *,
    provider: str,
    model: Any,
    outcome: str,
    started: float,
    error: BaseException | None = None,
    failure_class: str | None = None,
    attempt_number: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one provider attempt to a trace recorder's list."""
    if attempts is None:
        return None
    import time

    entry: dict[str, Any] = {
        "provider": _provider_label(provider),
        "model": model if isinstance(model, str) else None,
        "outcome": outcome,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
    }
    if attempt_number is not None:
        entry["attempt"] = attempt_number
    if error is not None:
        entry["error_code"] = (
            error.code
            if hasattr(error, "code") and isinstance(error.code, str)
            else "upstream_error"
        )
        entry["error"] = (f"{type(error).__name__}: {error}")[:300]
    if failure_class is not None:
        entry["failure_class"] = failure_class
    if error is not None:
        hint, header = parse_retry_after(error)
        if hint is not None:
            entry["retry_after_seconds"] = round(hint, 6)
        if header is not None:
            entry["retry_after_header"] = header
    if extra:
        entry.update(extra)
    attempts.append(entry)
    return entry


def _affinity_key_for_body(body: Mapping[str, Any]) -> str | None:
    """Derive a bounded session/prompt-cache affinity key from the request."""
    for field in ("previous_response_id", "conversation_id", "_og_session_id", "session_id"):
        value = body.get(field)
        if isinstance(value, str) and value.strip():
            return f"{field}:{value.strip()[:128]}"
    return None


def _record_attempt_retry(
    entry: dict[str, Any] | None,
    plan: RetryPlan,
    *,
    same_target: bool,
) -> None:
    if entry is None:
        return
    entry.update(plan.to_metadata())
    entry["same_target_retry"] = same_target


def _preferred_target_index(
    targets: Sequence[ProviderTarget],
    start_index: int,
    tracker: Any,
    requested_model: str,
) -> int:
    """Return the first target whose breaker is not open, as a hint only."""
    for index in range(start_index, len(targets)):
        target = targets[index]
        key = deployment_key(target.module, target.upstream_model or requested_model)
        state = tracker.peek_state(key)
        if state != "open":
            return index
    return start_index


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
    workspace_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
    max_attempts: int | None = None,
    continuation: bool | None = None,
) -> tuple[_OpenAIEnvelope, str]:
    """Run providers in order with ADR-007 failure classes and attempt caps.

    Returns ``(openai_envelope, used_module)``. When ``attempts`` is
    supplied, each provider attempt is appended for the trace store. The
    response ``model`` is always the caller's model ID (ADR-006), while each
    provider receives its own upstream model name.

    Retry policy: transient same-target retries use exponential backoff with
    jitter (or an honoured upstream ``Retry-After``/``retry-after-ms`` hint)
    bounded by a per-request time budget. Non-continuation requests only
    retry the final remaining target so fallback is not amplified; when an
    alternate target remains the request moves to it immediately.
    """
    import time

    settings = get_settings()
    retry_policy = RetryPolicy.from_settings(settings)
    cap = validate_max_attempts(
        max_attempts if max_attempts is not None else settings.max_native_attempts
    )
    targets = (
        tuple(providers)
        if providers
        else _targets_from_legacy(body, primary_module, fallback_module)
    )
    if not targets:
        raise RuntimeError("no provider targets available")
    targets = tuple(effective_targets(targets, cap))
    is_cont = is_continuation_request(body) if continuation is None else continuation
    model = body.get("model")
    requested = str(model) if isinstance(model, str) else ""
    affinity_key = _affinity_key_for_body(body)
    controller = RetryController(retry_policy)
    tracker = get_health_tracker()

    attempts_used = 0
    target_index = 0
    same_provider_retries = 0
    primary_error: BaseException | None = None
    last_module = targets[0].module
    last_error: BaseException | None = None

    while target_index < len(targets) and attempts_used < cap:
        target = targets[target_index]
        health_key = deployment_key(target.module, target.upstream_model or requested)
        allowed, health_reason = tracker.allow_request(health_key)
        if not allowed:
            next_index = _preferred_target_index(targets, target_index + 1, tracker, requested)
            if next_index > target_index and next_index < len(targets):
                next_target = targets[next_index]
                next_key = deployment_key(
                    next_target.module, next_target.upstream_model or requested
                )
                if tracker.peek_state(next_key) != "open":
                    target_index = next_index
                    same_provider_retries = 0
                    continue
            if attempts_used == 0:
                health_reason = "last-resort"
            else:
                break
        started = time.perf_counter()
        try:
            result = await _provider_chat(
                target.module,
                _body_for_target(body, target),
                workspace_id=workspace_id,
                affinity_key=affinity_key,
            )
        except ProviderNotConfiguredError as missing_key:
            attempts_used += 1
            _note_attempt(
                attempts,
                provider=target.module,
                model=model,
                outcome="error",
                started=started,
                error=missing_key,
                attempt_number=attempts_used,
                extra={"health_state": health_reason},
            )
            tracker.record_failure(health_key, attribution="credential", failure_class="credential")
            if target_index == 0 and same_provider_retries == 0 and primary_error is None:
                raise
            # A provider after an earlier failure with no key is still an
            # upstream failure, not 503 configuration_error.
            failure = _provider_failure(target.module, missing_key)
            raise failure from (primary_error or missing_key)
        except _RetryableError as retry_exc:
            failure_class = classify_failure(retry_exc.original)
            attempts_used += 1
            entry = _note_attempt(
                attempts,
                provider=target.module,
                model=model,
                outcome="error",
                started=started,
                error=retry_exc.original,
                failure_class=str(failure_class) if failure_class is not None else None,
                attempt_number=attempts_used,
                extra={"health_state": health_reason},
            )
            attribution = classify_failure_attribution(retry_exc.original)
            tracker.record_failure(
                health_key,
                attribution=attribution,
                failure_class=str(failure_class) if failure_class is not None else None,
            )
            last_module = target.module
            last_error = retry_exc.original
            if target_index == 0 and primary_error is None:
                primary_error = retry_exc.original
            retry_limit = CONTINUATION_MAX_RETRIES if is_cont else retry_policy.same_target_attempts
            same_target_allowed = is_cont or target_index == len(targets) - 1
            if (
                failure_class is not None
                and same_target_allowed
                and same_provider_retries < retry_limit
                and attempts_used < cap
            ):
                plan = controller.plan(retry_exc.original)
                if plan.should_wait:
                    _record_attempt_retry(entry, plan, same_target=True)
                    if plan.delay_seconds > 0:
                        await wait_for_retry(plan.delay_seconds)
                    same_provider_retries += 1
                    logger.info(
                        "provider failed; retrying same provider after backoff",
                        extra={
                            "provider": target.module,
                            "retry": same_provider_retries,
                            "failure_class": failure_class,
                            "retry_wait_ms": round(plan.delay_seconds * 1000.0, 3),
                            "retry_wait_source": plan.source,
                        },
                        exc_info=retry_exc.original,
                    )
                    continue
                _record_attempt_retry(entry, plan, same_target=True)
            target_index += 1
            same_provider_retries = 0
            if target_index < len(targets) and attempts_used < cap:
                logger.info(
                    "provider failed; retrying on next provider",
                    extra={
                        "failed": target.module,
                        "next": targets[target_index].module,
                        "failure_class": failure_class,
                    },
                    exc_info=retry_exc.original,
                )
                continue
            break
        except Exception as exc:
            attempts_used += 1
            tracker.record_failure(
                health_key,
                attribution=classify_failure_attribution(exc),
            )
            _note_attempt(
                attempts,
                provider=target.module,
                model=model,
                outcome="error",
                started=started,
                error=exc,
                attempt_number=attempts_used,
                extra={"health_state": health_reason},
            )
            raise
        else:
            attempts_used += 1
            tracker.record_success(health_key)
            if requested:
                result["model"] = requested
            _note_attempt(
                attempts,
                provider=target.module,
                model=model,
                outcome="success",
                started=started,
                attempt_number=attempts_used,
                extra={"health_state": health_reason},
            )
            return result, target.module

    failure = _provider_failure(
        last_module, last_error or RuntimeError("provider attempts exhausted")
    )
    raise failure from (primary_error or last_error)


def _provider_failure(provider_module: str, exc: BaseException) -> UpstreamError:
    """Build the error both servers map to 502. Caller does the raise."""
    return UpstreamError(
        f"upstream provider {provider_module} failed: {exc!r}",
        upstream_error_code(exc),
    )


# ── Streaming variant (pre-first-frame fallback only) ─────────────────────


class StreamFallbackError(Exception):
    """Raised when primary streaming fails before any frame is queued and
    fallback is either unset or also fails before its first frame.

    Wraps the original exception so the bridge can surface 502.
    """

    def __init__(self, original: BaseException, *, on_fallback: bool) -> None:
        super().__init__(str(original))
        self.original = original
        self.on_fallback = on_fallback


def first_frame_deadline_s() -> float:
    """Longest wait for a stream's first frame: one provider timeout for the
    primary, one for the fallback, and some slack.
    """
    return 2 * get_settings().default_timeout + 5.0


class _EmptyStreamError(UpstreamError):
    """The provider closed a stream before sending any data."""

    def __init__(self) -> None:
        super().__init__("upstream stream ended with no data", "upstream_invalid_response")


async def _first_chunk(iterator: AsyncGenerator[str, None]) -> str:
    """Pull the first frame. A stream that ends without one is a failure,
    not an empty success.
    """
    first = await _anext_or_none(iterator)
    if first is None:
        raise _EmptyStreamError
    return first


async def chat_stream_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    cancel: Any,
    providers: Sequence[ProviderTarget] | None = None,
    workspace_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
    max_attempts: int | None = None,
    continuation: bool | None = None,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames from providers in order before the first frame only.

    Mid-stream errors are never retried. Fallback follows the ADR-007
    failure classes, honours the native attempt cap and applies the bounded
    retry policy (backoff + jitter + Retry-After, clipped by the retry time
    budget) only before the first frame. Continuation requests retry the
    same provider up to three times for prompt-cache affinity.
    """
    import time

    from opengateway.credentials.service import get_credential_service
    from opengateway.mojo_bridge.chat import _to_chat_request

    service = get_credential_service()
    settings = get_settings()
    retry_policy = RetryPolicy.from_settings(settings)
    cap = validate_max_attempts(
        max_attempts if max_attempts is not None else settings.max_native_attempts
    )
    targets = (
        tuple(providers)
        if providers
        else _targets_from_legacy(body, primary_module, fallback_module)
    )
    if not targets:
        raise StreamFallbackError(RuntimeError("no provider targets available"), on_fallback=False)
    targets = tuple(effective_targets(targets, cap))
    is_cont = is_continuation_request(body) if continuation is None else continuation
    model = body.get("model")
    requested = str(model) if isinstance(model, str) else ""
    affinity_key = _affinity_key_for_body(body)
    controller = RetryController(retry_policy)
    tracker = get_health_tracker()
    last_primary_error: BaseException | None = None
    attempts_used = 0
    target_index = 0
    same_provider_retries = 0
    deadline = asyncio.get_running_loop().time() + first_frame_deadline_s()

    while target_index < len(targets) and attempts_used < cap:
        target = targets[target_index]
        on_fallback = target_index > 0
        health_key = deployment_key(target.module, target.upstream_model or requested)
        allowed, health_reason = tracker.allow_request(health_key)
        if not allowed:
            next_index = _preferred_target_index(targets, target_index + 1, tracker, requested)
            if next_index > target_index and next_index < len(targets):
                next_target = targets[next_index]
                next_key = deployment_key(
                    next_target.module, next_target.upstream_model or requested
                )
                if tracker.peek_state(next_key) != "open":
                    target_index = next_index
                    same_provider_retries = 0
                    continue
            if attempts_used == 0:
                health_reason = "last-resort"
            else:
                break
        started_at = time.perf_counter()
        attempt_noted = False
        try:
            provider, dispatch = _instantiate_provider_with_dispatch(
                target.module,
                _body_for_target(body, target),
                workspace_id=workspace_id,
                affinity_key=affinity_key,
            )
        except Exception as exc:
            attempts_used += 1
            tracker.record_failure(
                health_key,
                attribution=classify_failure_attribution(exc),
                failure_class=attempt_failure_class(exc),
            )
            _note_attempt(
                attempts,
                provider=target.module,
                model=model,
                outcome="error",
                started=started_at,
                error=exc,
                attempt_number=attempts_used,
                extra={"health_state": health_reason},
            )
            if target_index == 0 and same_provider_retries == 0 and last_primary_error is None:
                raise
            failure_class = classify_failure(exc)
            if (
                is_cont
                and failure_class is not None
                and same_provider_retries < CONTINUATION_MAX_RETRIES
                and attempts_used < cap
            ):
                plan = controller.plan(exc)
                if plan.should_wait:
                    waited = await wait_for_retry(plan.delay_seconds, cancel=cancel)
                    if not waited:
                        raise StreamFallbackError(exc, on_fallback=on_fallback) from exc
                    same_provider_retries += 1
                    continue
            raise StreamFallbackError(exc, on_fallback=on_fallback) from (last_primary_error or exc)

        provider_iter: AsyncGenerator[str, None] | None = None
        started = False
        try:
            request = _to_chat_request(_body_for_target(body, target), stream=True)
            provider_iter = provider.chat_stream(request)
            async with asyncio.timeout_at(deadline):
                first = await _first_chunk(provider_iter)
            started = True
            tracker.record_success(health_key)
            if dispatch.pool_provider and dispatch.pool_entry_id:
                service.report_pool_success(
                    dispatch.pool_provider,
                    dispatch.pool_entry_id,
                    affinity_key=affinity_key,
                    workspace_id=workspace_id,
                )
            yield _rewrite_stream_chunk_model(first, requested)
            if cancel.is_set():
                if not attempt_noted:
                    attempts_used += 1
                    _note_attempt(
                        attempts,
                        provider=target.module,
                        model=model,
                        outcome="success",
                        started=started_at,
                        attempt_number=attempts_used,
                        extra={"health_state": health_reason},
                    )
                    attempt_noted = True
                return
            async for chunk in provider_iter:
                if cancel.is_set():
                    if not attempt_noted:
                        attempts_used += 1
                        _note_attempt(
                            attempts,
                            provider=target.module,
                            model=model,
                            outcome="success",
                            started=started_at,
                            attempt_number=attempts_used,
                            extra={"health_state": health_reason},
                        )
                        attempt_noted = True
                    return
                yield _rewrite_stream_chunk_model(chunk, requested)
            if not attempt_noted:
                attempts_used += 1
                _note_attempt(
                    attempts,
                    provider=target.module,
                    model=model,
                    outcome="success",
                    started=started_at,
                    attempt_number=attempts_used,
                    extra={"health_state": health_reason},
                )
                attempt_noted = True
            return
        except Exception as exc:
            attempts_used += 1
            tracker.record_failure(
                health_key,
                attribution=classify_failure_attribution(exc),
                failure_class=attempt_failure_class(exc),
            )
            if dispatch.pool_provider and dispatch.pool_entry_id:
                service.report_pool_failure(
                    dispatch.pool_provider,
                    dispatch.pool_entry_id,
                    retryable=is_credential_failure(exc),
                    affinity_key=affinity_key,
                    workspace_id=workspace_id,
                )
            failure_class = classify_failure(exc)
            entry: dict[str, Any] | None = None
            if not attempt_noted:
                entry = _note_attempt(
                    attempts,
                    provider=target.module,
                    model=model,
                    outcome="error",
                    started=started_at,
                    error=exc,
                    failure_class=str(failure_class) if failure_class is not None else None,
                    attempt_number=attempts_used,
                    extra={"health_state": health_reason},
                )
                attempt_noted = True
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and (
                asyncio.get_running_loop().time() >= deadline
            ):
                raise StreamFallbackError(exc, on_fallback=on_fallback) from exc
            if started or not (is_fallback_error(exc) or isinstance(exc, _EmptyStreamError)):
                raise StreamFallbackError(exc, on_fallback=on_fallback) from (
                    exc
                    if target_index == 0 and same_provider_retries == 0
                    else (last_primary_error or exc)
                )
            if target_index == 0 and last_primary_error is None:
                last_primary_error = exc
            retry_limit = CONTINUATION_MAX_RETRIES if is_cont else retry_policy.same_target_attempts
            same_target_allowed = is_cont or target_index == len(targets) - 1
            if (
                failure_class is not None
                and same_target_allowed
                and same_provider_retries < retry_limit
                and attempts_used < cap
            ):
                plan = controller.plan(exc)
                if plan.should_wait:
                    _record_attempt_retry(entry, plan, same_target=True)
                    waited = await wait_for_retry(plan.delay_seconds, cancel=cancel)
                    if not waited:
                        raise StreamFallbackError(exc, on_fallback=on_fallback) from (
                            last_primary_error or exc
                        )
                    same_provider_retries += 1
                    logger.info(
                        "streaming provider failed before first frame; retrying same provider",
                        extra={
                            "provider": target.module,
                            "retry": same_provider_retries,
                            "failure_class": failure_class,
                            "retry_wait_ms": round(plan.delay_seconds * 1000.0, 3),
                            "retry_wait_source": plan.source,
                        },
                        exc_info=exc,
                    )
                    continue
                _record_attempt_retry(entry, plan, same_target=True)
            target_index += 1
            same_provider_retries = 0
            if target_index < len(targets) and attempts_used < cap:
                logger.info(
                    "streaming provider failed before first frame",
                    extra={
                        "provider": target.module,
                        "next": targets[target_index].module,
                        "failure_class": failure_class,
                    },
                    exc_info=exc,
                )
                continue
            raise StreamFallbackError(exc, on_fallback=on_fallback) from (last_primary_error or exc)
        finally:
            if provider_iter is not None:
                await provider_iter.aclose()
            await _close_provider(provider)
    raise StreamFallbackError(
        last_primary_error or RuntimeError("primary failed"),
        on_fallback=len(targets) > 1,
    )


def _instantiate_provider_with_dispatch(
    provider_module: str,
    body: dict[str, Any],
    *,
    workspace_id: str | None = None,
    affinity_key: str | None = None,
) -> tuple[BaseProvider, Any]:
    from opengateway.mojo_bridge.chat import _load_provider_class

    dispatch = _resolve_dispatch(provider_module, workspace_id, affinity_key)
    provider_cls = _load_provider_class(provider_module)
    instance: BaseProvider = _build_provider_instance(
        provider_cls,
        api_key=dispatch.api_key,
        base_url=dispatch.base_url,
    )
    return instance, dispatch


def _instantiate_provider(provider_module: str, body: dict[str, Any]) -> BaseProvider:
    instance, _dispatch = _instantiate_provider_with_dispatch(provider_module, body)
    return instance


async def _anext_or_none(iterator: AsyncGenerator[str, None]) -> str | None:
    """Pull the first item from ``iterator``; return ``None`` if it's
    exhausted without yielding.
    """
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return None
