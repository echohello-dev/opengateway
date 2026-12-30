"""Routing layer for the Mojo bridge (issue #4).

Two responsibilities, both pure helpers so the bridge stays symmetric
between the streaming and non-streaming paths:

1. ``resolve_route``: look up the ``RouteRule`` for a model. Returns
   ``None`` when the model has no explicit rule; the bridge then falls
   back to the legacy prefix-based provider selection.
2. ``estimate_request_cost_usd`` and ``estimate_request_tokens``:
   best-effort upper bounds on upstream cost and token use. They drive
   the per-key ``max_cost_usd`` cap and ``tpm_limit``.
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
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from opengateway.config import RouteRule, get_settings, output_token_limit
from opengateway.errors import ProviderNotConfiguredError, UpstreamError, upstream_error_code
from opengateway.providers.base import BaseProvider
from opengateway.providers.registry import HOSTED_BASE_URLS, hosted_name

logger = logging.getLogger("opengateway.mojo_bridge.routing")

_OpenAIEnvelope = dict[str, Any]


# Conservative average-chars-per-token for OpenAI-compatible tokenisers.
# Used for the prompt-cost estimate; over-estimation is the safe bias
# for a cap.
_CHARS_PER_TOKEN = 4


# Adapters with standalone settings fields.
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


def requires_api_key(provider_module: str) -> bool:
    return (
        provider_module in _PROVIDER_MODULE_TO_SETTINGS_API_KEY
        or hosted_name(provider_module) is not None
    )


def resolve_provider_api_key(provider_module: str) -> str | None:
    """Return the configured API key for ``provider_module``, or ``None``."""
    settings = get_settings()
    if name := hosted_name(provider_module):
        entry = settings.hosted_providers.get(name)
        return entry.api_key.get_secret_value().strip() if entry else None
    field = _PROVIDER_MODULE_TO_SETTINGS_API_KEY.get(provider_module)
    if field is None:
        return None
    value = getattr(settings, field, None)
    return str(value) if value else None


def resolve_provider_base_url(provider_module: str) -> str | None:
    """Return the configured base URL override for ``provider_module``."""
    settings = get_settings()
    if name := hosted_name(provider_module):
        entry = settings.hosted_providers.get(name)
        if entry and entry.base_url:
            return str(entry.base_url).rstrip("/")
        return HOSTED_BASE_URLS.get(name)
    field = _PROVIDER_MODULE_TO_SETTINGS_BASE_URL.get(provider_module)
    if field is None:
        return None
    value = getattr(settings, field, None)
    return str(value) if value else None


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
    request's ``max_tokens`` (when present) or the rule's
    ``max_output_tokens`` (when set). Worst-case is the right bias for
    a cost cap.
    """
    prompt_tokens = _prompt_tokens(body)
    max_completion = _completion_ceiling(rule, body)
    prompt_cost = (prompt_tokens / 1000.0) * rule.input_price_per_1k
    output_cost = (max_completion / 1000.0) * rule.output_price_per_1k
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


def _provider_call_kwargs(provider_module: str, body: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve the API key + base URL for ``provider_module``.

    Only enforces "API key configured" for modules with a registered
    key field or hosted registry entry. Custom adapters and test
    stubs that don't need a real key are passed through; their
    provider class can decide what to do with ``""``.
    """
    api_key = resolve_provider_api_key(provider_module)
    if not api_key and requires_api_key(provider_module):
        raise ProviderNotConfiguredError(provider_module)
    base_url = resolve_provider_base_url(provider_module)
    if hosted_name(provider_module) and not base_url:
        raise ValueError("Hosted provider requires a base URL")
    return api_key or "", base_url


async def _close_provider(provider: Any) -> None:
    """Close ``provider`` when it defines an async ``close`` hook."""
    close = getattr(provider, "close", None)
    if close is not None:
        await close()


async def _provider_chat(provider_module: str, body: dict[str, Any]) -> _OpenAIEnvelope:
    """Run a single non-streaming provider call, mapping transient
    failures to ``_RetryableError`` so ``chat_with_fallback`` can pick them
    up, and mapping non-retryable upstream HTTP errors to a plain
    ``RuntimeError`` so the bridge surfaces them as 502 (the
    conventional OpenAI-shaped upstream-error code).
    """
    from opengateway.mojo_bridge.chat import (
        _load_provider_class,
        _to_chat_request,
        _to_openai_response,
    )

    api_key, base_url = _provider_call_kwargs(provider_module, body)
    provider_cls = _load_provider_class(provider_module)
    provider = provider_cls(
        api_key=api_key,
        base_url=base_url,
        timeout=get_settings().default_timeout,
    )
    try:
        request = _to_chat_request(body)
        response = await provider.chat(request)
    except Exception as exc:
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
    finally:
        await _close_provider(provider)

    return _to_openai_response(response)


async def chat_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
) -> tuple[_OpenAIEnvelope, str]:
    """Run the primary provider, falling back to ``fallback_module`` once
    on a retryable failure.

    Returns ``(openai_envelope, used_module)``. ``used_module`` lets the
    caller log which path actually served the request.
    """
    try:
        result = await _provider_chat(primary_module, body)
        return result, primary_module
    except _RetryableError as primary_exc:
        if fallback_module is None or fallback_module == primary_module:
            exc = _provider_failure(primary_module, primary_exc.original)
            raise exc from primary_exc.original
        logger.info(
            "primary provider failed; retrying on fallback",
            extra={"primary": primary_module, "fallback": fallback_module},
            exc_info=primary_exc.original,
        )
        try:
            result = await _provider_chat(fallback_module, body)
            return result, fallback_module
        except ProviderNotConfiguredError:
            # The primary already failed. A fallback with no key is still
            # an upstream failure, not a missing-key configuration error.
            failure = _provider_failure(fallback_module, primary_exc.original)
            raise failure from primary_exc.original
        except _RetryableError as fallback_exc:
            failure = _provider_failure(fallback_module, fallback_exc.original)
            raise failure from primary_exc.original


def _provider_failure(provider_module: str, exc: BaseException) -> UpstreamError:
    """Build the error both servers map to 502. Caller does the raise."""
    return UpstreamError(
        f"upstream provider {provider_module} failed: {exc!r}", upstream_error_code(exc)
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


async def chat_stream_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    cancel: Any,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames from the primary provider, transparently
    retrying on the fallback *before the first frame is emitted*.

    Mid-stream errors (after frames have started) are not retried: the
    client already committed to receiving a stream from the primary
    provider, and silently swapping mid-flight would corrupt the SSE
    shape. The caller (``StreamHandle._run``) logs the failure and
    emits ``data: [DONE]`` so the client gets a clean terminator.
    """
    from opengateway.mojo_bridge.chat import (
        _to_chat_request,
    )

    # One deadline for both attempts, applied only until the first frame. It
    # cancels the pending read, so a provider that sends nothing but
    # keep-alives is closed and, being out of time, not retried.
    deadline = asyncio.get_running_loop().time() + first_frame_deadline_s()

    # ── Primary attempt ─────────────────────────────────────────────────
    primary = _instantiate_provider(primary_module, body)
    primary_failed: BaseException | None = None
    primary_started = False
    primary_iter: AsyncGenerator[str, None] | None = None
    try:
        request = _to_chat_request(body, stream=True)
        primary_iter = primary.chat_stream(request)
        async with asyncio.timeout_at(deadline):
            first = await _first_chunk(primary_iter)
        primary_started = True
        yield first
        if cancel.is_set():
            return
        async for chunk in primary_iter:
            if cancel.is_set():
                return
            yield chunk
        return
    except Exception as exc:
        # Nothing has been sent, so an empty stream is as safe to retry as a
        # dropped connection.
        retryable = is_retryable_error(exc) or isinstance(exc, _EmptyStreamError)
        if primary_started or not retryable:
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
    try:
        fallback = _instantiate_provider(fallback_module, body)
    except Exception as exc:
        raise StreamFallbackError(exc, on_fallback=True) from primary_failed

    fallback_iter: AsyncGenerator[str, None] | None = None
    try:
        request = _to_chat_request(body, stream=True)
        fallback_iter = fallback.chat_stream(request)
        async with asyncio.timeout_at(deadline):
            first = await _first_chunk(fallback_iter)
        yield first
        if cancel.is_set():
            return
        async for chunk in fallback_iter:
            if cancel.is_set():
                return
            yield chunk
    except Exception as exc:
        raise StreamFallbackError(exc, on_fallback=True) from primary_failed
    finally:
        if fallback_iter is not None:
            await fallback_iter.aclose()
        await _close_provider(fallback)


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


def _instantiate_provider(provider_module: str, body: dict[str, Any]) -> BaseProvider:
    from opengateway.mojo_bridge.chat import _load_provider_class

    api_key, base_url = _provider_call_kwargs(provider_module, body)
    provider_cls = _load_provider_class(provider_module)
    instance: BaseProvider = provider_cls(
        api_key=api_key,
        base_url=base_url,
        timeout=get_settings().default_timeout,
    )
    return instance


async def _anext_or_none(iterator: AsyncGenerator[str, None]) -> str | None:
    """Pull the first item from ``iterator``; return ``None`` if it's
    exhausted without yielding.
    """
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return None
