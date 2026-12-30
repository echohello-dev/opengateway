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

import json
import logging
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from opengateway.config import RouteRule, get_settings
from opengateway.errors import ProviderNotConfiguredError
from opengateway.providers.base import BaseProvider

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
# Mirrors ``opengateway/mojo/main.mojo::_select_provider_module`` and
# ``opengateway/mojo/test_router.mojo::select_provider_module``. Drift
# is guarded by ``tests/test_mojo_bridge.py::test_routing_rules_match_mojo_router``.
_PREFIX_TO_MODULE = {
    "gpt-": "opengateway.providers.openai",
    "openai/": "opengateway.providers.openai",
    "claude-": "opengateway.providers.anthropic",
    "anthropic/": "opengateway.providers.anthropic",
    "bedrock/": "opengateway.providers.bedrock",
    "amazon.": "opengateway.providers.bedrock",
}


def resolve_provider_module(model: str) -> str:
    """Return the provider module for ``model``, or ``""`` when nothing matches.

    ``ROUTES_JSON`` wins over the legacy prefix table. The Mojo handler
    calls this before authentication so a model that exists only in the
    routing table is not rejected as unknown, and an unmatched name still
    fails with ``400 unknown model`` before any provider call.
    """
    if not isinstance(model, str) or not model:
        return ""
    _rule, module = resolve_route(model)
    return module


def resolve_route(model: str, default_module: str = "") -> tuple[RouteRule | None, str]:
    """Return the ``RouteRule`` for ``model`` (or ``None``) and the
    provider module name to use.

    When ``settings.routes`` is non-empty and contains an entry for
    ``model``, that rule wins. Otherwise we fall through to the
    caller-supplied ``default_module`` (the Mojo router's prefix-based
    guess), and finally to the prefix table so pre-#4 deployments
    route identically to before.

    Returns a ``(rule, provider_module)`` tuple. ``rule`` is ``None``
    when falling through to the prefix table (no pricing available —
    the bridge skips the cost cap in that case).
    """
    settings = get_settings()
    for rule in settings.routes:
        if rule.model == model:
            return rule, _module_name_for(rule.primary)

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
    for prefix, module in _PREFIX_TO_MODULE.items():
        if model.startswith(prefix):
            return module
    return ""


def resolve_provider_api_key(
    provider_module: str, *, workspace_id: str | None = None
) -> str | None:
    """Return the configured API key for ``provider_module``, or ``None``.

    Uses the credential store precedence (workload identity > key pool >
    stored credential > environment), without consuming a rotate-pool
    cursor or advancing health state.
    """
    from opengateway.credentials.service import get_credential_service

    service = get_credential_service()
    dispatch = service.resolve_provider_credential(
        provider_module,
        workspace_id=workspace_id,
        advance=False,
    )
    if dispatch is None:
        return None
    return dispatch.api_key


def resolve_provider_base_url(provider_module: str) -> str | None:
    """Return the configured base URL override for ``provider_module``."""
    from opengateway.credentials.service import get_credential_service

    service = get_credential_service()
    provider = provider_module.rsplit(".", 1)[-1]
    return service._base_url_for(provider_module, provider)


def _provider_requires_credential(provider_module: str) -> bool:
    if provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY:
        return True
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

    return get_credential_service().preflight_provider_credential(
        provider_module, workspace_id=workspace_id
    )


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


def estimate_request_cost_usd(rule: RouteRule, body: dict[str, Any]) -> float:
    """Upper-bound estimate of the upstream dollar cost for ``body``.

    Inputs are estimated by JSON-serialising the messages and dividing
    by ``_CHARS_PER_TOKEN``; outputs are bounded by either the
    request's ``max_tokens`` (when present) or the rule's
    ``max_output_tokens`` (when set). Worst-case is the right bias for
    a cost cap.
    """
    try:
        prompt_chars = len(json.dumps(body.get("messages", []), default=str))
    except (TypeError, ValueError):
        prompt_chars = 0
    prompt_tokens = max(1, prompt_chars // _CHARS_PER_TOKEN)

    max_completion = body.get("max_tokens")
    if max_completion is None:
        max_completion = rule.max_output_tokens
    if max_completion is None:
        # Last-resort ceiling so a misconfigured rule can't make the
        # estimate silently zero. 4k is a common default for cheap
        # models and won't over-estimate by orders of magnitude.
        max_completion = 4096

    prompt_cost = (prompt_tokens / 1000.0) * rule.input_price_per_1k
    output_cost = (int(max_completion) / 1000.0) * rule.output_price_per_1k
    return prompt_cost + output_cost


def is_retryable_error(exc: BaseException) -> bool:
    """True for failures where a same-request retry against another
    provider is likely to succeed.

    Covers the canonical transient set: 5xx upstream, 429 too-many-
    requests, and transport-level connection / timeout errors. 4xx
    other than 429 (auth, validation, schema) are *not* retryable.
    The request is broken, not the provider.

    httpx 0.28 ``ConnectTimeout`` subclasses ``TimeoutException`` only,
    not ``ConnectError``. ``ReadError`` and ``WriteError`` subclass
    ``NetworkError``, not ``ConnectError``. Listing the bases (plus
    those two network errors) matches the documented connection /
    timeout contract. ``CloseError`` stays out: it can fire while
    releasing a connection after the response was already received.
    """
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
    """Internal signal: a provider call failed with a retryable error.

    Raised by the chat helpers in this module when ``chat_with_fallback``
    should swap to the configured fallback provider. Carries the original
    exception so the bridge can surface it when both providers fail.
    """

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


def _resolve_dispatch(provider_module: str, workspace_id: str | None = None) -> Any:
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
    )
    if dispatch is None:
        if (
            provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY
            or service.find_pool(provider) is not None
        ):
            raise ProviderNotConfiguredError(provider_module)
        return ResolvedDispatch(
            api_key="",
            base_url=resolve_provider_base_url(provider_module),
            source="unset",
        )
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
            dispatch = _resolve_dispatch(provider_module, workspace_id)
        except ProviderNotConfiguredError:
            if last_exc is not None and is_retryable_error(last_exc):
                raise _RetryableError(last_exc) from last_exc
            raise
        provider_cls = _load_provider_class(provider_module)
        provider = provider_cls(api_key=dispatch.api_key, base_url=dispatch.base_url)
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
                raise RuntimeError(
                    f"upstream provider {provider_module} returned {exc.response.status_code}"
                ) from exc
            raise
        else:
            if dispatch.pool_provider and dispatch.pool_entry_id:
                service.report_pool_success(dispatch.pool_provider, dispatch.pool_entry_id)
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
) -> None:
    """Append one provider attempt to a trace recorder's list."""
    if attempts is None:
        return
    import time

    entry: dict[str, Any] = {
        "provider": _provider_label(provider),
        "model": model if isinstance(model, str) else None,
        "outcome": outcome,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
    }
    if error is not None:
        entry["error_code"] = (
            error.code
            if hasattr(error, "code") and isinstance(error.code, str)
            else "upstream_error"
        )
        entry["error"] = (f"{type(error).__name__}: {error}")[:300]
    attempts.append(entry)


async def chat_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    workspace_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
) -> tuple[_OpenAIEnvelope, str]:
    """Run the primary provider, falling back to ``fallback_module`` once
    on a retryable failure.

    Returns ``(openai_envelope, used_module)``. ``used_module`` lets the
    caller log which path actually served the request. When ``attempts``
    is supplied, each provider attempt is appended for the trace store.
    """
    import time

    model = body.get("model")
    primary_started = time.perf_counter()
    try:
        result = await _provider_chat(primary_module, body, workspace_id=workspace_id)
    except _RetryableError as primary_exc:
        _note_attempt(
            attempts,
            provider=primary_module,
            model=model,
            outcome="error",
            started=primary_started,
            error=primary_exc.original,
        )
        if fallback_module is None or fallback_module == primary_module:
            exc = _provider_failure(primary_module, primary_exc.original)
            raise exc from primary_exc.original
        logger.info(
            "primary provider failed; retrying on fallback",
            extra={"primary": primary_module, "fallback": fallback_module},
            exc_info=primary_exc.original,
        )
        fallback_started = time.perf_counter()
        try:
            result = await _provider_chat(fallback_module, body, workspace_id=workspace_id)
        except ProviderNotConfiguredError as missing_key:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="error",
                started=fallback_started,
                error=missing_key,
            )
            # The primary already failed. A fallback with no key is still
            # an upstream failure, not a missing-key configuration error.
            failure = _provider_failure(fallback_module, missing_key)
            raise failure from primary_exc.original
        except _RetryableError as fallback_exc:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="error",
                started=fallback_started,
                error=fallback_exc.original,
            )
            failure = _provider_failure(fallback_module, fallback_exc.original)
            raise failure from primary_exc.original
        except Exception as fallback_exc:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="error",
                started=fallback_started,
                error=fallback_exc,
            )
            raise
        _note_attempt(
            attempts,
            provider=fallback_module,
            model=model,
            outcome="success",
            started=fallback_started,
        )
        return result, fallback_module
    except Exception as primary_exc:
        _note_attempt(
            attempts,
            provider=primary_module,
            model=model,
            outcome="error",
            started=primary_started,
            error=primary_exc,
        )
        raise
    _note_attempt(
        attempts,
        provider=primary_module,
        model=model,
        outcome="success",
        started=primary_started,
    )
    return result, primary_module


def _provider_failure(provider_module: str, exc: BaseException) -> RuntimeError:
    """Build the ``RuntimeError`` the bridge maps to 502. Caller does the raise."""
    return RuntimeError(f"upstream provider {provider_module} failed: {exc!r}")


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


async def chat_stream_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    cancel: Any,
    workspace_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames from the primary provider, transparently
    retrying on the fallback *before the first frame is emitted*.

    Mid-stream errors (after frames have started) are not retried: the
    client already committed to receiving a stream from the primary
    provider, and silently swapping mid-flight would corrupt the SSE
    shape. The caller logs the failure and emits the dialect-native
    in-stream error event (``data: {"error": ...}`` then ``[DONE]``).

    Key-pool entry failures are reported to the pool health tracker on
    both the primary and fallback paths.
    """
    import time

    from opengateway.credentials.service import get_credential_service
    from opengateway.mojo_bridge.chat import (
        _to_chat_request,
    )

    service = get_credential_service()
    model = body.get("model")

    # ── Primary attempt ─────────────────────────────────────────────────
    primary_started_at = time.perf_counter()
    primary_attempt_noted = False
    primary, primary_dispatch = _instantiate_provider_with_dispatch(
        primary_module, body, workspace_id=workspace_id
    )
    primary_failed: BaseException | None = None
    primary_started = False
    primary_iter: AsyncGenerator[str, None] | None = None
    try:
        request = _to_chat_request(body, stream=True)
        primary_iter = primary.chat_stream(request)
        first = await _anext_or_none(primary_iter)
        if primary_dispatch.pool_provider and primary_dispatch.pool_entry_id:
            service.report_pool_success(
                primary_dispatch.pool_provider, primary_dispatch.pool_entry_id
            )
        if first is None:
            _note_attempt(
                attempts,
                provider=primary_module,
                model=model,
                outcome="success",
                started=primary_started_at,
            )
            primary_attempt_noted = True
            return
        primary_started = True
        yield first
        if cancel.is_set():
            if not primary_attempt_noted:
                _note_attempt(
                    attempts,
                    provider=primary_module,
                    model=model,
                    outcome="success",
                    started=primary_started_at,
                )
                primary_attempt_noted = True
            return
        async for chunk in primary_iter:
            if cancel.is_set():
                if not primary_attempt_noted:
                    _note_attempt(
                        attempts,
                        provider=primary_module,
                        model=model,
                        outcome="success",
                        started=primary_started_at,
                    )
                    primary_attempt_noted = True
                return
            yield chunk
        if not primary_attempt_noted:
            _note_attempt(
                attempts,
                provider=primary_module,
                model=model,
                outcome="success",
                started=primary_started_at,
            )
            primary_attempt_noted = True
        return
    except Exception as exc:
        if primary_dispatch.pool_provider and primary_dispatch.pool_entry_id:
            service.report_pool_failure(
                primary_dispatch.pool_provider,
                primary_dispatch.pool_entry_id,
                retryable=is_credential_failure(exc),
            )
        if not primary_attempt_noted:
            _note_attempt(
                attempts,
                provider=primary_module,
                model=model,
                outcome="error",
                started=primary_started_at,
                error=exc,
            )
            primary_attempt_noted = True
        if primary_started or not is_retryable_error(exc):
            raise StreamFallbackError(exc, on_fallback=False) from exc
        primary_failed = exc
        logger.info(
            "streaming primary failed before first frame",
            extra={"primary": primary_module},
            exc_info=exc,
        )
    finally:
        if primary_iter is not None:
            await primary_iter.aclose()
        await _close_provider(primary)

    # ── Fallback attempt ───────────────────────────────────────────────
    if fallback_module is None or fallback_module == primary_module or primary_failed is None:
        raise StreamFallbackError(
            primary_failed or RuntimeError("primary failed"), on_fallback=False
        )

    logger.info(
        "retried streaming on fallback",
        extra={"primary": primary_module, "fallback": fallback_module},
    )
    fallback_started_at = time.perf_counter()
    try:
        fallback, fallback_dispatch = _instantiate_provider_with_dispatch(
            fallback_module, body, workspace_id=workspace_id
        )
    except Exception as exc:
        _note_attempt(
            attempts,
            provider=fallback_module,
            model=model,
            outcome="error",
            started=fallback_started_at,
            error=exc,
        )
        raise StreamFallbackError(exc, on_fallback=True) from primary_failed

    fallback_attempt_noted = False
    fallback_iter: AsyncGenerator[str, None] | None = None
    try:
        request = _to_chat_request(body, stream=True)
        fallback_iter = fallback.chat_stream(request)
        first = await _anext_or_none(fallback_iter)
        if fallback_dispatch.pool_provider and fallback_dispatch.pool_entry_id:
            service.report_pool_success(
                fallback_dispatch.pool_provider, fallback_dispatch.pool_entry_id
            )
        if first is None:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="success",
                started=fallback_started_at,
            )
            fallback_attempt_noted = True
            return
        yield first
        if cancel.is_set():
            if not fallback_attempt_noted:
                _note_attempt(
                    attempts,
                    provider=fallback_module,
                    model=model,
                    outcome="success",
                    started=fallback_started_at,
                )
                fallback_attempt_noted = True
            return
        async for chunk in fallback_iter:
            if cancel.is_set():
                if not fallback_attempt_noted:
                    _note_attempt(
                        attempts,
                        provider=fallback_module,
                        model=model,
                        outcome="success",
                        started=fallback_started_at,
                    )
                    fallback_attempt_noted = True
                return
            yield chunk
        if not fallback_attempt_noted:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="success",
                started=fallback_started_at,
            )
            fallback_attempt_noted = True
    except Exception as exc:
        if fallback_dispatch.pool_provider and fallback_dispatch.pool_entry_id:
            service.report_pool_failure(
                fallback_dispatch.pool_provider,
                fallback_dispatch.pool_entry_id,
                retryable=is_credential_failure(exc),
            )
        if not fallback_attempt_noted:
            _note_attempt(
                attempts,
                provider=fallback_module,
                model=model,
                outcome="error",
                started=fallback_started_at,
                error=exc,
            )
            fallback_attempt_noted = True
        raise StreamFallbackError(exc, on_fallback=True) from primary_failed
    finally:
        if fallback_iter is not None:
            await fallback_iter.aclose()
        await _close_provider(fallback)


def _instantiate_provider_with_dispatch(
    provider_module: str,
    body: dict[str, Any],
    *,
    workspace_id: str | None = None,
) -> tuple[BaseProvider, Any]:
    from opengateway.mojo_bridge.chat import _load_provider_class

    dispatch = _resolve_dispatch(provider_module, workspace_id)
    provider_cls = _load_provider_class(provider_module)
    instance: BaseProvider = provider_cls(api_key=dispatch.api_key, base_url=dispatch.base_url)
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
