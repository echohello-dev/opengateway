"""Shared dialect request preparation, dispatch, streaming and errors.

Both the FastAPI dev server and the Mojo Python bridge call these helpers
so auth-independent validation, model routing, fidelity negotiation,
budget/rate checks, credentials, provider fallback, usage recording,
trace capture and response storage stay identical across servers.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from opengateway.budgets import (
    ConcurrencyLease,
    LimitContext,
    acquire_concurrency,
    evaluate_request,
    now_iso,
    record_spend,
    release_reservation,
    validate_output_token_cap,
)
from opengateway.capabilities import capabilities_for_targets
from opengateway.catalogue import (
    ResolvedModel,
    enforce_workspace_active,
    key_can_access_model,
    parse_provider_controls,
    resolve_model,
    trust_headers_for_model,
)
from opengateway.dialects.common import DialectRequest
from opengateway.errors import (
    BudgetExceededError,
    GatewayError,
    GuardrailBlockedError,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderAdapterMissingError,
    ProviderNotConfiguredError,
    anthropic_error_body,
    gemini_error_body,
    openai_error_body,
    retry_headers,
    to_gateway_error,
)
from opengateway.failover import parse_max_attempts_header
from opengateway.fidelity import (
    FidelityPolicy,
    NegotiationResult,
    StructuredOutputRequirement,
    check_response_structured_output,
    check_structured_output,
    negotiate_request,
    parse_fidelity_policy,
    structured_output_error,
    structured_output_requirement,
)
from opengateway.guardrails import (
    apply_stream_output_guardrails,
    run_input_guardrails,
    run_output_guardrails,
)
from opengateway.metrics import observe_tokens
from opengateway.mojo_bridge.chat import _enforce_rate_limit, _enforce_tpm_limit
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    _provider_requires_credential,
    chat_stream_with_fallback,
    chat_with_fallback,
    preflight_provider_credential,
    resolve_route,
)
from opengateway.response_store import get_response_store
from opengateway.traces import TraceContext, provider_name
from opengateway.usage import response_usage_headers


@dataclass
class PreparedDialect:
    request: DialectRequest
    auth: Any
    policy: FidelityPolicy
    resolved: ResolvedModel
    negotiation: NegotiationResult
    route: Any
    primary_module: str
    fallback_module: str | None
    response_headers: dict[str, str]
    structured_output: StructuredOutputRequirement | None
    previous_messages: list[dict[str, Any]] = field(default_factory=list)
    workspace_id: str | None = None
    max_attempts: int | None = None
    budget_ctx: LimitContext | None = None
    accepted_at: str | None = None
    lease: ConcurrencyLease | None = None
    reservation_id: str | None = None


@dataclass
class OpenStream:
    stream: AsyncGenerator[str, None]
    first_chunk: str | None
    cancel: threading.Event


def _auth_is_within_budget(auth: Any) -> bool:
    max_budget = getattr(auth, "max_budget", None)
    if max_budget is None:
        return True
    budget_used = getattr(auth, "budget_used", 0.0) or 0.0
    return float(budget_used) < float(max_budget)


def _load_previous_messages(request: DialectRequest, auth: Any) -> list[dict[str, Any]]:
    previous_id = request.metadata.get("previous_response_id")
    if not previous_id:
        return []
    try:
        record = get_response_store().load(str(previous_id), str(auth.key_id))
    except Exception as exc:
        raise GatewayError(
            "stored response state is unavailable",
            code="continuation_unavailable",
        ) from exc
    if record is None:
        raise GatewayError(f"previous response not found: {previous_id}", code="not_found")
    messages = record.get("messages")
    if not isinstance(messages, list):
        return []
    return [dict(item) for item in messages if isinstance(item, dict)]


def _apply_responses_context(request: DialectRequest, auth: Any) -> list[dict[str, Any]]:
    previous_messages = _load_previous_messages(request, auth)
    meta = request.metadata
    input_messages = meta.get("input_messages")
    if not isinstance(input_messages, list):
        input_messages = []
    messages: list[dict[str, Any]] = []
    instructions = meta.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})
    messages.extend(previous_messages)
    messages.extend(input_messages)
    request.chat_body["messages"] = messages
    return previous_messages


def prepare_dialect_request(
    request: DialectRequest,
    auth: Any,
    *,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    workspace_id: str | None = None,
    max_attempts_header: str | None = None,
    trace: TraceContext | None = None,
) -> PreparedDialect:
    policy = parse_fidelity_policy(fidelity_header)
    allow, preference = parse_provider_controls(provider_header, provider_order_header)
    max_attempts = parse_max_attempts_header(max_attempts_header)
    workspace_id = workspace_id or getattr(auth, "workspace_id", None)
    enforce_workspace_active(workspace_id=workspace_id)

    previous_messages: list[dict[str, Any]] = []
    if request.dialect == "responses":
        previous_messages = _apply_responses_context(request, auth)
    guarded_body = run_input_guardrails(
        request.chat_body,
        model=request.model,
        workspace=workspace_id,
        trace=trace,
        key_id=str(getattr(auth, "key_id", "") or ""),
        request_id=(trace.request_id if trace is not None else None),
    )
    if guarded_body is not request.chat_body:
        request.chat_body = guarded_body
    if not request.count_tokens:
        validate_output_token_cap(request.chat_body)

    resolved: ResolvedModel | None = None
    resolution_error: ModelNotFoundError | None = None
    try:
        resolved = resolve_model(
            request.model,
            dialect=request.dialect,
            provider_allow=allow,
            provider_order=preference,
            request_body=request.chat_body,
            key_models=getattr(auth, "models", None),
            workspace_id=workspace_id,
        )
    except ModelNotFoundError as exc:
        resolution_error = exc
    if resolved is not None:
        if not key_can_access_model(getattr(auth, "models", None), resolved):
            raise PermissionDeniedError(f"model not allowed for this key: {request.model}")
    elif getattr(auth, "models", None) is not None and request.model not in auth.models:
        raise PermissionDeniedError(f"model not allowed for this key: {request.model}")

    if not request.count_tokens and not _auth_is_within_budget(auth):
        raise BudgetExceededError("budget exceeded")
    if resolution_error is not None:
        raise resolution_error
    assert resolved is not None

    route, _resolved_module = resolve_route(request.model)
    budget_ctx: LimitContext | None = None
    accepted_at: str | None = None
    evaluation_headers: dict[str, str] = {}
    applicable_budgets: tuple[Any, ...] = ()
    reservation_id: str | None = None
    if not request.count_tokens:
        budget_ctx = LimitContext.from_auth(auth, request.model)
        accepted_at = now_iso()
        evaluation = evaluate_request(
            budget_ctx,
            request.model,
            request.chat_body,
            route=route,
            resolved=resolved,
        )
        reservation_id = evaluation.reservation_id
        evaluation_headers = dict(evaluation.headers)
        applicable_budgets = evaluation.applicable_budgets
    lease: ConcurrencyLease | None = None
    try:
        _enforce_rate_limit(str(auth.key_id), getattr(auth, "rpm_limit", None))
        if not request.count_tokens:
            _enforce_tpm_limit(
                str(auth.key_id),
                getattr(auth, "tpm_limit", None),
                request.chat_body,
                max_output_tokens=(getattr(route, "max_output_tokens", None) if route else None),
            )

        targets = resolved.targets
        if not targets:
            raise GatewayError(
                f"all providers are off for model {request.model}",
                code="provider_unavailable",
            )
        primary_module = targets[0].module
        fallback_module = targets[1].module if len(targets) > 1 else None

        beta = request.metadata.get("anthropic_beta")
        if isinstance(beta, list) and beta:
            request.chat_body["_og_provider_headers"] = {
                "anthropic-beta": ",".join(str(x) for x in beta)
            }

        selected_model = getattr(resolved, "selected_model", None) or request.model
        capabilities = capabilities_for_targets(selected_model, targets, dialect=request.dialect)
        negotiation = negotiate_request(
            request.chat_body,
            capabilities,
            policy,
            field_map=request.field_map,
        )
        effective = negotiation.body
        structured = structured_output_requirement(effective)

        if not request.count_tokens:
            try:
                if _provider_requires_credential(
                    primary_module
                ) and not preflight_provider_credential(primary_module, workspace_id=workspace_id):
                    raise ProviderNotConfiguredError(primary_module)
            except ProviderNotConfiguredError as exc:
                raise to_gateway_error(exc) from exc

        if budget_ctx is not None:
            lease = acquire_concurrency(budget_ctx, applicable_budgets)
    except BaseException:
        if reservation_id:
            release_reservation(reservation_id)
        if lease is not None:
            lease.release()
        raise
    response_headers = dict(evaluation_headers)
    response_headers.update(negotiation.headers())
    if resolved.entry is not None and resolved.entry.trust == "unreviewed":
        response_headers["x-og-model-trust"] = "unreviewed"
    else:
        response_headers.update(trust_headers_for_model(request.model))
    return PreparedDialect(
        request=request,
        auth=auth,
        policy=policy,
        resolved=resolved,
        negotiation=negotiation,
        route=route,
        primary_module=primary_module,
        fallback_module=fallback_module,
        response_headers=response_headers,
        structured_output=structured,
        previous_messages=previous_messages,
        workspace_id=workspace_id,
        max_attempts=max_attempts,
        budget_ctx=budget_ctx,
        accepted_at=accepted_at,
        lease=lease,
        reservation_id=reservation_id,
    )


def _upstream_error() -> GatewayError:
    return GatewayError("upstream provider error", code="upstream_error")


def _release_prepared_lease(prepared: PreparedDialect) -> None:
    lease = prepared.lease
    prepared.lease = None
    if lease is not None:
        lease.release()
    reservation_id = getattr(prepared, "reservation_id", None)
    if hasattr(prepared, "reservation_id"):
        prepared.reservation_id = None
    if reservation_id:
        release_reservation(str(reservation_id))


async def execute_unary(prepared: PreparedDialect, trace: TraceContext) -> dict[str, Any]:
    """Run the canonical chat completion and record usage/trace."""
    try:
        try:
            envelope, used_module = await chat_with_fallback(
                prepared.negotiation.body,
                primary_module=prepared.primary_module,
                fallback_module=prepared.fallback_module,
                providers=prepared.resolved.targets,
                attempts=trace.attempts,
                workspace_id=prepared.workspace_id,
                max_attempts=prepared.max_attempts,
            )
        except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
            raise to_gateway_error(exc) from exc
        except RuntimeError as exc:
            raise _upstream_error() from exc

        usage = envelope.get("usage") or {}
        total_tokens = int(usage.get("total_tokens") or 0) if isinstance(usage, dict) else 0
        record_usage_for(str(prepared.auth.key_id), total_tokens)
        if prepared.budget_ctx is not None and total_tokens > 0:
            record_spend(
                prepared.budget_ctx,
                prepared.request.model,
                usage if isinstance(usage, dict) else {},
                route=prepared.route,
                resolved=prepared.resolved,
                used_module=used_module,
                accepted_at=prepared.accepted_at,
                reservation_id=prepared.reservation_id,
            )
            prepared.reservation_id = None
        observe_tokens(prepared.request.model, total_tokens)
        failure = check_response_structured_output(prepared.structured_output, envelope)
        if failure is not None:
            raise structured_output_error(failure)
        envelope = run_output_guardrails(
            envelope,
            model=prepared.request.model,
            workspace=prepared.workspace_id,
            trace=trace,
            key_id=str(getattr(prepared.auth, "key_id", "") or ""),
            request_id=(trace.request_id if trace is not None else None),
        )
        prepared.response_headers.update(response_usage_headers(prepared.route, usage))
        trace.finish_success(
            result=envelope,
            route=prepared.route,
            provider=provider_name(used_module),
            primary_provider=provider_name(prepared.primary_module),
            usage=usage if isinstance(usage, dict) else None,
        )
        trace.submit()
        return envelope
    finally:
        _release_prepared_lease(prepared)


def count_input_tokens(prepared: PreparedDialect) -> int:
    from opengateway.dialects.common import estimate_input_tokens

    return estimate_input_tokens(prepared.negotiation.body)


def record_count_tokens_trace(prepared: PreparedDialect, trace: TraceContext, tokens: int) -> None:
    trace.finish_success(
        route=prepared.route,
        provider=None,
        primary_provider=provider_name(prepared.primary_module),
        usage={"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
    )
    trace.submit()


def _create_stream(
    prepared: PreparedDialect, trace: TraceContext, cancel: threading.Event
) -> AsyncGenerator[str, None]:
    return chat_stream_with_fallback(
        prepared.negotiation.body,
        primary_module=prepared.primary_module,
        fallback_module=prepared.fallback_module,
        cancel=cancel,
        providers=prepared.resolved.targets,
        attempts=trace.attempts,
        workspace_id=prepared.workspace_id,
        max_attempts=prepared.max_attempts,
    )


async def _abandon_stream(stream: AsyncGenerator[str, None], prepared: PreparedDialect) -> None:
    try:
        await stream.aclose()
    except BaseException:
        pass
    finally:
        _release_prepared_lease(prepared)


async def open_dialect_stream(prepared: PreparedDialect, trace: TraceContext) -> OpenStream:
    """Start a stream and pull the first frame so pre-stream errors stay JSON."""
    cancel = threading.Event()
    stream = _create_stream(prepared, trace, cancel)
    try:
        first_chunk = await _anext_or_none(stream)
    except BaseException as exc:
        # Clean up on every failure path (including unexpected exceptions
        # and cancellation) so the stream and concurrency lease never leak.
        try:
            await stream.aclose()
        finally:
            _release_prepared_lease(prepared)
        if isinstance(exc, (ProviderAdapterMissingError, ProviderNotConfiguredError)):
            raise to_gateway_error(exc) from exc
        if isinstance(exc, (StreamFallbackError, RuntimeError)):
            raise _upstream_error() from exc
        raise
    return OpenStream(stream=stream, first_chunk=first_chunk, cancel=cancel)


async def dialect_stream_frames(
    prepared: PreparedDialect,
    translator: Any,
    trace: TraceContext,
    *,
    opened: OpenStream | None = None,
) -> AsyncGenerator[str, None]:
    """Relay an upstream chat stream as dialect-native SSE frames."""
    cancel: threading.Event
    stream: AsyncGenerator[str, None]
    first_chunk: str | None
    client_gone = False
    stream_failed = False
    if opened is not None:
        stream = opened.stream
        first_chunk = opened.first_chunk
        cancel = opened.cancel
    else:
        cancel = threading.Event()
        stream = _create_stream(prepared, trace, cancel)
        first_chunk = None
        try:
            first_chunk = await _anext_or_none(stream)
        except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
            error = to_gateway_error(exc)
            trace.finish_error(
                error,
                route=prepared.route,
                provider=None,
                primary_provider=provider_name(prepared.primary_module),
            )
            trace.submit()
            yield translator.error(error)
            await _abandon_stream(stream, prepared)
            return
        except (StreamFallbackError, RuntimeError):
            error = _upstream_error()
            trace.finish_error(
                error,
                route=prepared.route,
                provider=None,
                primary_provider=provider_name(prepared.primary_module),
            )
            trace.submit()
            yield translator.error(error)
            await _abandon_stream(stream, prepared)
            return

    from opengateway.usage import (
        extract_completion_delta,
        has_observed_usage,
        settle_stream_usage,
    )

    completion_parts: list[str] = []

    def process(chunk: str) -> list[str]:
        guarded, blocked = apply_stream_output_guardrails(
            chunk,
            model=prepared.request.model,
            workspace=prepared.workspace_id,
            trace=trace,
            key_id=str(getattr(prepared.auth, "key_id", "") or ""),
            request_id=(trace.request_id if trace is not None else None),
        )
        if blocked is not None:
            raise blocked
        chunk = guarded
        if trace is not None:
            trace.capture_stream_chunk(chunk)
        piece = extract_completion_delta(chunk)
        if piece:
            completion_parts.append(piece)
        frames: list[str] = translator.feed(chunk)
        return frames

    try:
        try:
            for frame in translator.start():
                yield frame
            if first_chunk is not None:
                for frame in process(first_chunk):
                    yield frame
            async for chunk in stream:
                for frame in process(chunk):
                    yield frame
        except GuardrailBlockedError as exc:
            stream_failed = True
            if trace is not None:
                trace.finish_error(
                    exc,
                    status_code=200,
                    route=prepared.route,
                    provider=None,
                    primary_provider=provider_name(prepared.primary_module),
                )
            yield translator.error(exc)
            return
        except StreamFallbackError:
            stream_failed = True
            trace.finish_error(
                status_code=200,
                error_code="upstream_error",
                error_message="upstream provider error",
                route=prepared.route,
                provider=None,
                primary_provider=provider_name(prepared.primary_module),
            )
            yield translator.error(_upstream_error())
            return
        except (GeneratorExit, asyncio.CancelledError):
            client_gone = True
            raise

        failure = check_structured_output(prepared.structured_output, translator.accumulator.text)
        if failure is not None:
            stream_failed = True
            error = structured_output_error(failure)
            trace.finish_error(
                status_code=200,
                error_code="structured_output_failed",
                error_message=failure,
                route=prepared.route,
                provider=None,
                primary_provider=provider_name(prepared.primary_module),
            )
            if hasattr(translator, "failed"):
                for frame in translator.failed(error):
                    yield frame
            else:
                yield translator.error(error)
            return
        for frame in translator.finish():
            yield frame
        if prepared.request.dialect == "responses":
            history = (
                translator.history_message() if hasattr(translator, "history_message") else None
            )
            save_responses_history(prepared, history)
    finally:
        observed: Any = translator.usage() if hasattr(translator, "usage") else {}
        if not isinstance(observed, dict):
            observed = {}
        completion_text = "".join(completion_parts)
        failed_only = stream_failed and not client_gone
        skip_empty_failure = (
            failed_only and not completion_text and not has_observed_usage(observed)
        )
        settled_usage: dict[str, int] = {"total_tokens": 0}
        if not skip_empty_failure:
            settled_usage, metadata = settle_stream_usage(
                prepared.negotiation.body,
                completion_text,
                observed,
                cancelled=client_gone,
                failed=failed_only,
            )
            total_tokens = int(settled_usage.get("total_tokens") or 0)
            record_usage_for(str(prepared.auth.key_id), total_tokens)
            if prepared.budget_ctx is not None and total_tokens > 0:
                record_spend(
                    prepared.budget_ctx,
                    prepared.request.model,
                    settled_usage,
                    route=prepared.route,
                    resolved=prepared.resolved,
                    accepted_at=prepared.accepted_at,
                    metadata=metadata,
                    reservation_id=prepared.reservation_id,
                )
                prepared.reservation_id = None
            observe_tokens(prepared.request.model, total_tokens)
        if trace is not None:
            if client_gone:
                trace.finish_cancelled(
                    usage=settled_usage,
                    route=prepared.route,
                    provider=None,
                )
            elif not stream_failed:
                trace.finish_success(
                    route=prepared.route,
                    provider=None,
                    primary_provider=provider_name(prepared.primary_module),
                    usage=settled_usage,
                    stream=True,
                )
            trace.submit()
        cancel.set()
        try:
            await stream.aclose()
        finally:
            _release_prepared_lease(prepared)


def save_responses_history(prepared: PreparedDialect, assistant_message: Any) -> None:
    if prepared.request.dialect != "responses":
        return
    if not prepared.request.metadata.get("store", True):
        return
    if not isinstance(assistant_message, dict):
        return
    response_id = str(prepared.request.metadata.get("response_id") or f"resp_{uuid.uuid4().hex}")
    prepared.request.metadata["response_id"] = response_id
    input_messages = prepared.request.metadata.get("input_messages") or []
    conversation: list[dict[str, Any]] = []
    conversation.extend(prepared.previous_messages)
    conversation.extend(item for item in input_messages if isinstance(item, dict))
    conversation.append(assistant_message)
    try:
        from opengateway.config import get_settings

        ttl = float(get_settings().response_store_ttl_seconds)
        from opengateway.response_store import purge_expired_responses

        store = get_response_store()
        store.save(
            response_id,
            str(prepared.auth.key_id),
            {
                "messages": conversation,
                "model": prepared.request.model,
                "created_at": time.time(),
            },
            ttl,
        )
        purge_expired_responses(store=store)
    except Exception:
        # Storing response state must not fail an already successful call.
        import logging

        logging.getLogger("opengateway.dialects").warning(
            "failed to store response state", exc_info=True
        )


# ── Error envelope helpers ──────────────────────────────────────────────────


def dialect_error_body(
    error: GatewayError, dialect: str, request_id: str | None = None
) -> dict[str, Any]:
    if dialect == "anthropic":
        return anthropic_error_body(error, request_id)
    if dialect == "gemini":
        return gemini_error_body(error)
    return openai_error_body(error)


def dialect_error_response(
    error: GatewayError, dialect: str, request_id: str | None = None
) -> tuple[int, dict[str, Any], dict[str, str]]:
    body = dialect_error_body(error, dialect, request_id)
    headers = retry_headers(error)
    return error.status, body, headers


def format_gateway_error(
    exc: BaseException, dialect: str, request_id: str | None = None
) -> dict[str, Any]:
    """Build the ``{"status", "body", "headers"}`` bridge envelope for a dialect."""
    error = to_gateway_error(exc)
    body = dialect_error_body(error, dialect, request_id)
    return {
        "status": error.status,
        "body": json.dumps(body, separators=(",", ":")),
        "headers": [[name, value] for name, value in retry_headers(error).items()],
    }


def response_dialect_for(request: DialectRequest) -> str:
    if request.dialect == "responses":
        return "openai"
    return request.dialect
