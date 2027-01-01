"""Chat completion entry point callable from Mojo.

Synchronous wrapper around the async provider layer. Returns a JSON-serialisable
dict that the Mojo handler passes back through the bridge envelope.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Sequence
from typing import Any

from opengateway.budgets import (
    LimitContext,
    acquire_concurrency,
    evaluate_request,
    now_iso,
    record_spend,
    release_reservation,
    validate_output_token_cap,
)
from opengateway.capabilities import capabilities_for
from opengateway.catalogue import (
    ResolvedModel,
    enforce_workspace_active,
    key_can_access_model,
    parse_provider_controls,
    resolve_model,
    trust_headers_for_model,
)
from opengateway.errors import (
    BudgetExceededError,
    InvalidRequestError,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderAdapterMissingError,
    RateLimitedError,
)
from opengateway.failover import parse_max_attempts_header
from opengateway.fidelity import (
    check_response_structured_output,
    negotiate_request,
    parse_fidelity_policy,
    structured_output_error,
    structured_output_requirement,
)
from opengateway.guardrails import run_input_guardrails, run_output_guardrails
from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.routing import (
    ProviderTarget,
    chat_with_fallback,
    estimate_request_cost_usd,
    estimate_request_tokens,
    resolve_route,
)
from opengateway.mojo_bridge.token_metrics import observe_bridge_tokens
from opengateway.providers.base import ChatRequest
from opengateway.traces import TraceContext, provider_name
from opengateway.usage import response_usage_headers

logger = logging.getLogger("opengateway.mojo_bridge.chat")


def health_check() -> dict[str, str]:
    return {"status": "ok"}


def chat_completion(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    _trace: TraceContext | None = None,
    max_attempts_header: str | None = None,
) -> dict[str, Any]:
    """Drive a chat completion request synchronously.

    Args:
        body: OpenAI-compatible request body (model, messages, temperature, ...).
        authorization: Raw Authorization header value (may be None).
        provider_module: Fully-qualified Python module path that exposes a
            ``BaseProvider`` subclass for the requested model.
        fidelity_header: Raw ``x-og-fidelity`` header value (may be None).

    Returns:
        OpenAI-compatible response dict.

    Raises:
        GatewayError: coded refusal (auth, validation, access, budget,
            rate limit, fidelity); see ``opengateway.errors.ERROR_CODES``.
        RuntimeError: upstream provider failure.
    """
    result, _headers = chat_completion_with_headers(
        body,
        authorization,
        provider_module,
        fidelity_header,
        provider_header,
        provider_order_header,
        _trace=_trace,
        max_attempts_header=max_attempts_header,
    )
    return result


def chat_completion_with_headers(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    _trace: TraceContext | None = None,
    max_attempts_header: str | None = None,
) -> tuple[dict[str, Any], list[list[str]]]:
    """Like :func:`chat_completion`, also returning response headers.

    The headers list is the Mojo bridge's ``[[name, value], ...]`` shape
    and carries ``x-og-degradation`` when best_effort changed the request.
    """
    auth = authenticate_authorization(authorization)
    _validate_request(body)
    body = run_input_guardrails(
        body,
        model=str(body.get("model")),
        workspace=auth.workspace_id,
        trace=_trace,
        key_id=auth.key_id,
        request_id=(_trace.request_id if _trace is not None else None),
    )
    policy = parse_fidelity_policy(fidelity_header)
    allow, preference = parse_provider_controls(provider_header, provider_order_header)
    max_attempts = parse_max_attempts_header(max_attempts_header)
    enforce_workspace_active(workspace_id=auth.workspace_id)
    resolved: ResolvedModel | None = None
    resolution_error: ModelNotFoundError | None = None
    try:
        resolved = resolve_model(
            body["model"],
            provider_allow=allow,
            provider_order=preference,
            default_module=provider_module,
            request_body=body,
            key_models=auth.models,
            workspace_id=auth.workspace_id,
        )
    except ModelNotFoundError as exc:
        resolution_error = exc
    if resolved is not None:
        _enforce_model_access(auth, body["model"], resolved)
    elif auth.models is not None and body["model"] not in auth.models:
        raise PermissionDeniedError(f"model not allowed for this key: {body['model']}")
    _enforce_budget(auth)
    if resolution_error is not None:
        raise resolution_error
    assert resolved is not None

    route, resolved_primary = resolve_route(body["model"], default_module=provider_module)
    model_name = str(body["model"])
    budget_ctx = LimitContext.from_auth(auth, model_name)
    accepted_at = now_iso()
    evaluation = evaluate_request(
        budget_ctx,
        model_name,
        body,
        route=route,
        resolved=resolved,
    )
    reservation_id = evaluation.reservation_id
    lease: Any = None
    try:
        lease = acquire_concurrency(budget_ctx, evaluation.applicable_budgets)
        _enforce_rate_limit(auth.key_id, auth.rpm_limit)
        _enforce_tpm_limit(
            auth.key_id,
            auth.tpm_limit,
            body,
            route=route,
        )

        targets = resolved.targets
        primary_module = targets[0].module
        fallback_module = targets[1].module if len(targets) > 1 else None
        capabilities = capabilities_for(resolved.selected_model or model_name, primary_module)
        negotiation = negotiate_request(body, capabilities, policy)
        effective_body = negotiation.body

        attempts = _trace.attempts if _trace is not None else None
        result, used_module = _run_with_fallback(
            effective_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            providers=targets,
            workspace_id=auth.workspace_id,
            attempts=attempts,
            max_attempts=max_attempts,
        )
        if used_module != primary_module:
            logger.info(
                "chat served by fallback provider",
                extra={"model": effective_body["model"], "fallback": used_module},
            )
        usage = result.get("usage") or {}
        total_tokens = int(usage.get("total_tokens", 0) or 0)
        record_usage_for(auth.key_id, total_tokens)
        record_spend(
            budget_ctx,
            model_name,
            usage if isinstance(usage, dict) else {},
            route=route,
            resolved=resolved,
            used_module=used_module,
            accepted_at=accepted_at,
            reservation_id=reservation_id,
        )
        reservation_id = None
        observe_bridge_tokens(str(effective_body["model"]), total_tokens)

        structured_output = structured_output_requirement(effective_body)
        failure = check_response_structured_output(structured_output, result)
        if failure is not None:
            error = structured_output_error(failure)
            if _trace is not None:
                _trace.finish_error(
                    error,
                    route=route,
                    provider=provider_name(used_module),
                    primary_provider=provider_name(primary_module),
                    usage=usage if isinstance(usage, dict) else None,
                )
                _trace.submit()
            raise error
        try:
            result = run_output_guardrails(
                result,
                model=model_name,
                workspace=auth.workspace_id,
                trace=_trace,
                key_id=auth.key_id,
                request_id=(_trace.request_id if _trace is not None else None),
            )
        except Exception as exc:
            if _trace is not None and not getattr(_trace, "_finished", False):
                _trace.finish_error(
                    exc,
                    route=route,
                    provider=provider_name(used_module),
                    primary_provider=provider_name(primary_module),
                    usage=usage if isinstance(usage, dict) else None,
                )
                _trace.submit()
            raise

        if _trace is not None:
            _trace.finish_success(
                result=result,
                route=route,
                provider=provider_name(used_module),
                primary_provider=provider_name(primary_module),
                usage=usage if isinstance(usage, dict) else None,
            )
            _trace.submit()

        response_headers = dict(evaluation.headers)
        response_headers.update(negotiation.headers())
        response_headers.update(trust_headers_for_model(body["model"]))
        response_headers.update(
            response_usage_headers(route, usage if isinstance(usage, dict) else None)
        )
        headers = [[name, value] for name, value in response_headers.items()]
        return result, headers
    finally:
        if reservation_id:
            release_reservation(reservation_id)
        if lease is not None:
            lease.release()


def _run_with_fallback(
    body: dict[str, Any],
    *,
    primary_module: str,
    fallback_module: str | None,
    providers: Sequence[ProviderTarget] | None = None,
    workspace_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
    max_attempts: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Drive the async fallback helper from a sync entry point.

    ``chat_with_fallback`` is async to give the streaming path a single
    shared abstraction; this thin wrapper is the sync-side adapter.
    """
    import asyncio

    return asyncio.run(
        chat_with_fallback(
            body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            providers=providers,
            workspace_id=workspace_id,
            attempts=attempts,
            max_attempts=max_attempts,
        )
    )


def _module_name_for(provider: str) -> str:
    if "." in provider:
        return provider
    return f"opengateway.providers.{provider}"


def _validate_request(body: dict[str, Any]) -> None:
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise InvalidRequestError("missing or empty field: model")
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        raise InvalidRequestError("missing or empty field: messages")
    validate_output_token_cap(body)


def _enforce_model_access(
    auth: AuthResult, model: str, resolved: ResolvedModel | None = None
) -> None:
    if resolved is not None:
        if not key_can_access_model(auth.models, resolved):
            raise PermissionDeniedError(f"model not allowed for this key: {model}")
        return
    if auth.models is not None and model not in auth.models:
        raise PermissionDeniedError(f"model not allowed for this key: {model}")


def _enforce_budget(auth: AuthResult) -> None:
    """Token-denominated budget check (ADR-003 §166)."""
    if auth.max_budget is not None and auth.budget_used >= auth.max_budget:
        raise BudgetExceededError("budget exceeded")


def _enforce_cost_cap(max_cost_usd: float | None, route: Any, body: dict[str, Any]) -> None:
    """Per-key dollar cost cap (issue #4).

    Skipped when no route is configured (legacy prefix-based routing
    has no pricing data) or when the key has no cap. Over-estimation
    is the right bias here: better to reject than to overspend.

    Raises ``budget_exceeded`` (HTTP 402, ``x-should-retry: false``),
    matching the token-budget rejection (ADR-005). FastAPI calls the
    same helper so both servers share the estimate and the message.
    """
    if max_cost_usd is None or route is None:
        return
    estimated = estimate_request_cost_usd(route, body)
    if estimated > max_cost_usd:
        raise BudgetExceededError(
            f"cost budget exceeded: estimated ${estimated:.4f} > max_cost_usd ${max_cost_usd:.4f}"
        )


def _enforce_rate_limit(key_id: str, rpm_limit: int | None) -> None:
    """Per-key RPM check against the distributed limiter.

    No-op when the key has no ``rpm_limit`` or no limiter is
    configured. Fails open on Redis errors (see ratelimit.py).

    Raises ``rate_limited`` (HTTP 429) with ``retry-after`` set to the
    time left in the current one-minute window. FastAPI calls the same helper, after the cost cap and before
    provider resolution, so both servers share the check.
    """
    if rpm_limit is None:
        return
    from opengateway.mojo_bridge.ratelimit import get_limiter

    limiter = get_limiter()
    if limiter is None:
        return
    if not limiter.allow(key_id, rpm_limit):
        raise RateLimitedError(
            f"rate limit exceeded: {rpm_limit} rpm",
            retry_after_s=_seconds_until_next_window(),
        )


def _enforce_tpm_limit(
    key_id: str,
    tpm_limit: int | None,
    body: dict[str, Any],
    *,
    max_output_tokens: int | None = None,
    route: Any = None,
) -> None:
    """Per-key TPM admission check against the distributed limiter.

    Charges a conservative estimate of prompt tokens plus the requested
    maximum output tokens (or route/default ceiling) using the same
    weighted sliding window as RPM. Fails open on Redis errors like RPM.
    """
    if tpm_limit is None:
        return
    from opengateway.mojo_bridge.ratelimit import get_limiter

    limiter = get_limiter()
    if limiter is None:
        return
    allow_tokens = getattr(limiter, "allow_tokens", None)
    if not callable(allow_tokens):
        return
    if route is None and max_output_tokens is not None:
        from types import SimpleNamespace

        route = SimpleNamespace(max_output_tokens=max_output_tokens)
    estimated = estimate_request_tokens(route, body)
    if not allow_tokens(key_id, tpm_limit, estimated):
        raise RateLimitedError(
            f"rate limit exceeded: {tpm_limit} tpm",
            retry_after_s=_seconds_until_next_window(),
            extra_headers={
                "x-og-limit-scope": "key",
                "x-og-limit-kind": "tpm",
            },
            limit={"scope": "key", "window": "tpm"},
        )


def _seconds_until_next_window() -> float:
    """Seconds until the limiter's current one-minute bucket rolls over."""
    import time

    return 60.0 - (time.time() % 60.0)


def _enforce_tpm(
    key_id: str,
    tpm_limit: int | None,
    route: Any,
    body: dict[str, Any],
) -> None:
    """Compatibility helper for the route-aware TPM admission check."""
    _enforce_tpm_limit(key_id, tpm_limit, body, route=route)


def _to_chat_request(body: dict[str, Any], *, stream: bool = False) -> ChatRequest:
    extra = {
        k: v
        for k, v in body.items()
        if k
        not in {
            "model",
            "messages",
            "temperature",
            "max_tokens",
            "top_p",
            "stream",
            "_og_provider_headers",
        }
        and not str(k).startswith("_og_")
    }
    if stream:
        # Guarantee a usage-bearing final chunk so the bridge can record
        # spend for streamed requests; spec-compliant for OpenAI-shaped
        # upstreams and harmless to clients.
        extra.setdefault("stream_options", {"include_usage": True})
    raw_headers = body.get("_og_provider_headers")
    headers = (
        {str(name): str(value) for name, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    return ChatRequest(
        model=body["model"],
        messages=body["messages"],
        temperature=body.get("temperature"),
        max_tokens=body.get("max_tokens"),
        top_p=body.get("top_p"),
        stream=stream,
        extra=extra,
        headers=headers,
    )


def _to_openai_response(response: Any) -> dict[str, Any]:
    return {
        "id": response.id,
        "object": "chat.completion",
        "created": 0,
        "model": response.model,
        "choices": [
            {
                "index": 0,
                "message": response.openai_message(),
                "finish_reason": response.finish_reason,
            }
        ],
        "usage": response.usage,
    }


def _resolve_provider_api_key(provider_module: str) -> str | None:
    """Return the configured API key for ``provider_module``.

    Centralised in ``routing`` so the streaming path uses the same
    lookup. Kept here as a thin alias for the helpers below.
    """
    from opengateway.mojo_bridge.routing import resolve_provider_api_key

    return resolve_provider_api_key(provider_module)


def _resolve_provider_base_url(provider_module: str) -> str | None:
    from opengateway.mojo_bridge.routing import resolve_provider_base_url

    return resolve_provider_base_url(provider_module)


def _load_provider_class(provider_module: str) -> Any:
    """Load the provider class from ``provider_module``.

    Scans the module for the first concrete ``BaseProvider`` subclass
    rather than deriving a class name from the module name, so provider
    modules are free to name their class ``OpenAIProvider`` (not
    ``OpenaiProvider``) or anything else.

    A missing module raises :class:`ProviderAdapterMissingError` so both
    servers can return 503 before any upstream call. A missing import
    inside an installed adapter still propagates.
    """
    from opengateway.providers.base import BaseProvider
    from opengateway.providers.registry import hosted_name

    if hosted_name(provider_module):
        from opengateway.providers.openai import OpenAIProvider

        return OpenAIProvider

    try:
        module = importlib.import_module(provider_module)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing == provider_module or provider_module.startswith(f"{missing}."):
            raise ProviderAdapterMissingError(provider_module) from exc
        raise
    for attr in vars(module).values():
        if isinstance(attr, type) and issubclass(attr, BaseProvider) and attr is not BaseProvider:
            return attr
    raise RuntimeError(f"provider module {provider_module} has no provider class")
