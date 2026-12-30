from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncGenerator, Callable
from typing import Any, Literal

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from opengateway.alerts import (
    Actor,
    attempt_delivery,
    create_channel,
    delete_channel,
    evaluate_alerts,
    get_channel_summary,
    list_channels,
    list_deliveries,
    list_visible_alerts,
    mark_alert_read,
    mark_all_alerts_read,
    process_due_deliveries,
    test_send,
    unread_count,
    update_channel,
)
from opengateway.auth import AuthService, VirtualKey
from opengateway.budgets import (
    ConcurrencyLease,
    LimitContext,
    acquire_concurrency,
    create_budget,
    delete_budget,
    evaluate_request,
    get_budget,
    limits_for_key,
    list_budgets,
    now_iso,
    record_spend,
    reprice_unknown_spend,
    spend_report,
    update_budget,
)
from opengateway.capabilities import capabilities_for
from opengateway.catalogue import (
    enforce_workspace_active,
    key_can_access_model,
    parse_provider_controls,
    resolve_model,
)
from opengateway.config import get_settings
from opengateway.errors import (
    BudgetExceededError,
    GatewayError,
    InvalidJsonError,
    InvalidRequestError,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderAdapterMissingError,
    code_for_status,
    openai_error_body,
    retry_headers,
    stream_error_frame,
    to_gateway_error,
    upstream_stream_error_frame,
)
from opengateway.fidelity import (
    FIDELITY_HEADER,
    StructuredOutputRequirement,
    check_response_structured_output,
    check_structured_output,
    extract_stream_delta_content,
    negotiate_request,
    parse_fidelity_policy,
    structured_output_error,
    structured_output_requirement,
)
from opengateway.metrics import HttpMetricsMiddleware, observe_tokens, render_metrics
from opengateway.mojo_bridge.chat import (
    _enforce_rate_limit,
    _validate_request,
)
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.models import handle_get_model, handle_list_models
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    _provider_requires_credential,
    chat_stream_with_fallback,
    chat_with_fallback,
    preflight_provider_credential,
    resolve_route,
)
from opengateway.mojo_bridge.stream import _extract_total_tokens
from opengateway.request_id import RequestIdMiddleware
from opengateway.router import ProviderNotConfiguredError, Router
from opengateway.sse import format_data_event
from opengateway.traces import (
    TraceContext,
    get_trace,
    list_traces,
    new_trace,
    observability_status,
    provider_name,
    request_id_from_state,
    session_traces,
    set_runtime_recording,
)

logger = structlog.get_logger()


class ChatCompletionRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]]
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    stream: bool = False

    model_config = ConfigDict(extra="allow")


class CredentialUpsertRequest(BaseModel):
    provider: str
    kind: Literal["key", "companion", "bearer-token", "slot"] | None = None
    value: str
    companion: dict[str, str] | None = None

    model_config = ConfigDict(extra="forbid")


class CredentialCreateRequest(CredentialUpsertRequest):
    name: str = Field(min_length=1)


class BudgetCreateRequest(BaseModel):
    id: str | None = None
    scope: str
    target: str | None = None
    scope_id: str | None = None
    limit_usd: float = Field(gt=0)
    window: str = "total"
    on_limit: str = "refuse"
    mode: str | None = None
    unknown_price: str | None = None
    thresholds: list[float] | None = None
    workspace_id: str | None = None
    org_id: str | None = None
    metadata: dict[str, Any] | None = None

    model_config = ConfigDict(extra="forbid")


class BudgetUpdateRequest(BaseModel):
    limit_usd: float | None = Field(default=None, gt=0)
    window: str | None = None
    on_limit: str | None = None
    mode: str | None = None
    unknown_price: str | None = None
    thresholds: list[float] | None = None
    target: str | None = None
    workspace_id: str | None = None
    org_id: str | None = None

    model_config = ConfigDict(extra="forbid")


class AlertChannelCreateRequest(BaseModel):
    id: str | None = None
    name: str
    kind: str
    config: dict[str, Any] | None = None
    to: str | list[str] | None = None
    email: str | None = None
    webhook_url: str | None = None
    url: str | None = None
    channel: str | None = None
    recipient_role: str | None = None
    workspace_id: str | None = None
    org_id: str | None = None

    model_config = ConfigDict(extra="forbid")


class AlertChannelUpdateRequest(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    recipient_role: str | None = None
    workspace_id: str | None = None
    org_id: str | None = None

    model_config = ConfigDict(extra="forbid")


class AlertTestSendRequest(BaseModel):
    kind: str | None = None
    to: str | None = None
    email: str | None = None
    recipient: str | None = None
    webhook_url: str | None = None
    url: str | None = None
    channel_id: str | None = None
    channel: str | None = None

    model_config = ConfigDict(extra="forbid")


class RepriceRequest(BaseModel):
    model: str
    input_price_per_1k: float
    output_price_per_1k: float

    model_config = ConfigDict(extra="forbid")


# --- Dependencies ---


def get_auth_service() -> AuthService:
    settings = get_settings()
    return AuthService(root_key=settings.root_key)


def get_router() -> Router:
    return Router()


async def get_virtual_key(
    request: Request,
    auth: AuthService = Depends(get_auth_service),
) -> VirtualKey:
    return await auth.authenticate(request)


async def get_admin_key(
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> VirtualKey:
    """Management endpoints accept admin/root keys only, never inference keys."""
    if not virtual_key.is_admin:
        raise PermissionDeniedError("admin key required")
    return virtual_key


def _credential_service() -> Any:
    from opengateway.credentials.service import get_credential_service

    return get_credential_service()


def _management_error(exc: Exception) -> GatewayError:
    from opengateway.credentials.crypto import (
        CredentialConfigurationError,
        CredentialCryptoError,
    )
    from opengateway.credentials.pools import KeyPoolConfigurationError
    from opengateway.credentials.service import CredentialValidationError
    from opengateway.credentials.store import CredentialStoreError

    if isinstance(exc, CredentialValidationError):
        return InvalidRequestError(str(exc))
    if isinstance(
        exc,
        (
            CredentialConfigurationError,
            CredentialCryptoError,
            CredentialStoreError,
            KeyPoolConfigurationError,
        ),
    ):
        return GatewayError(str(exc), code="provider_not_configured")
    raise exc


async def _relay_chat_stream(
    stream: AsyncGenerator[str, None],
    first_chunk: str | None,
    *,
    key_id: str,
    model: str,
    cancel: threading.Event,
    on_mid_stream_error: Callable[[StreamFallbackError], None],
    structured_output: StructuredOutputRequirement | None = None,
    trace: TraceContext | None = None,
    route: Any = None,
    primary_module: str | None = None,
    budget_ctx: LimitContext | None = None,
    accepted_at: str | None = None,
    resolved: Any = None,
    lease: ConcurrencyLease | None = None,
) -> AsyncGenerator[str, None]:
    """Forward upstream chunks as SSE and record usage when the stream finishes.

    A client disconnect (``GeneratorExit`` or task cancellation) skips
    the usage write, matching the Mojo bridge pump.
    """
    total_tokens = 0
    usage: dict[str, int] = {}
    client_gone = False
    stream_failed = False
    content_parts: list[str] = []

    def note(chunk: str | None) -> None:
        nonlocal total_tokens, usage
        if not chunk:
            return
        found = _extract_total_tokens(chunk)
        if found:
            total_tokens = found
        parsed = _extract_stream_usage(chunk)
        if parsed:
            usage = parsed
        if trace is not None:
            trace.capture_stream_chunk(chunk)

    try:
        try:
            if first_chunk is not None:
                note(first_chunk)
                piece = extract_stream_delta_content(first_chunk)
                if piece:
                    content_parts.append(piece)
                yield format_data_event(first_chunk)
                async for chunk in stream:
                    note(chunk)
                    piece = extract_stream_delta_content(chunk)
                    if piece:
                        content_parts.append(piece)
                    yield format_data_event(chunk)
        except StreamFallbackError as exc:
            stream_failed = True
            on_mid_stream_error(exc)
            if trace is not None:
                trace.finish_error(
                    status_code=200,
                    error_code="upstream_error",
                    error_message="upstream provider error",
                    route=route,
                    provider=_stream_provider(trace),
                    primary_provider=provider_name(primary_module),
                )
            # Headers are already sent: report the failure in-stream, in
            # the Chat Completions shape, after any text already relayed.
            yield upstream_stream_error_frame()
            return
        except (GeneratorExit, asyncio.CancelledError):
            client_gone = True
            raise
        failure = check_structured_output(structured_output, "".join(content_parts))
        if failure is not None:
            stream_failed = True
            if trace is not None:
                trace.finish_error(
                    status_code=200,
                    error_code="structured_output_failed",
                    error_message=failure,
                    route=route,
                    provider=_stream_provider(trace),
                    primary_provider=provider_name(primary_module),
                )
            yield stream_error_frame(structured_output_error(failure))
            return
        yield "data: [DONE]\n\n"
    finally:
        if not client_gone:
            record_usage_for(key_id, total_tokens)
            observe_tokens(model, total_tokens)
            if budget_ctx is not None and total_tokens > 0:
                record_spend(
                    budget_ctx,
                    model,
                    usage or {"total_tokens": total_tokens},
                    route=route,
                    resolved=resolved,
                    accepted_at=accepted_at,
                )
        if lease is not None:
            lease.release()
        if trace is not None:
            if client_gone:
                trace.finish_cancelled()
            elif not stream_failed:
                trace.finish_success(
                    route=route,
                    provider=_stream_provider(trace),
                    primary_provider=provider_name(primary_module),
                    usage={"total_tokens": total_tokens},
                    stream=True,
                )
            trace.submit()
        cancel.set()
        await stream.aclose()


def _extract_stream_usage(chunk: str) -> dict[str, int]:
    if '"usage"' not in chunk:
        return {}
    try:
        payload = json.loads(chunk)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {}
    result: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            result[key] = int(value)
    return result


def _stream_provider(trace: TraceContext) -> str | None:
    for attempt in reversed(trace.attempts):
        if attempt.get("outcome") == "success":
            value = attempt.get("provider")
            return str(value) if value else None
    if trace.attempts:
        value = trace.attempts[-1].get("provider")
        return str(value) if value else None
    return None


# --- App ---

_alert_worker_task: asyncio.Task[None] | None = None


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    global _alert_worker_task
    settings = get_settings()
    if settings.alert_eval_interval_seconds > 0:
        _alert_worker_task = asyncio.create_task(_alert_worker_loop())
    try:
        yield
    finally:
        task = _alert_worker_task
        _alert_worker_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="OpenGateway",
    version="0.1.0",
    description="Open-source AI gateway. All features free.",
    lifespan=_lifespan,
)
app.add_middleware(HttpMetricsMiddleware)
# Outermost, so health, metrics, errors, and streams all carry the id.
app.add_middleware(RequestIdMiddleware)


def gateway_error_response(error: GatewayError) -> JSONResponse:
    """Same body and headers as the Mojo bridge's ``error_response``."""
    return JSONResponse(
        status_code=error.status,
        content=openai_error_body(error),
        headers=retry_headers(error),
    )


@app.exception_handler(GatewayError)
async def gateway_error_handler(_request: Request, exc: GatewayError) -> JSONResponse:
    return gateway_error_response(exc)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Framework errors (404 route, 405 method) get a coded envelope too."""
    message = exc.detail if isinstance(exc.detail, str) and exc.detail else "invalid request"
    error = GatewayError(message, code=code_for_status(exc.status_code))
    response = gateway_error_response(error)
    response.status_code = exc.status_code
    for name, value in (exc.headers or {}).items():
        response.headers[name] = value
    return response


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Read a JSON object. Auth has already run, matching the bridge order."""
    raw = await request.body()
    if not raw:
        raise InvalidJsonError("empty request body")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return payload


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus text scrape. Unauthenticated, matching the Mojo server.

    ``ENABLE_METRICS=false`` returns 404 and the middleware records nothing.
    """
    if not get_settings().enable_metrics:
        return gateway_error_response(GatewayError("Not Found", code="not_found"))
    payload, content_type = render_metrics()
    return Response(content=payload, headers={"Content-Type": content_type})


def _envelope_response(envelope: dict[str, Any]) -> Response:
    return JSONResponse(
        status_code=int(envelope["status"]),
        content=json.loads(str(envelope["body"])),
        headers={str(name): str(value) for name, value in envelope.get("headers", [])},
    )


@app.get("/v1/models")
async def list_models(request: Request, include_unavailable: bool = False) -> Response:
    """List models the calling key can call, without calling a provider."""
    envelope = handle_list_models(
        request.headers.get("authorization"),
        request.headers.get("x-goog-api-key"),
        include_unavailable=include_unavailable,
    )
    return _envelope_response(envelope)


@app.get("/v1/models/{model_id:path}")
async def get_model(model_id: str, request: Request) -> Response:
    """Single-model lookup with route and provider metadata."""
    envelope = handle_get_model(
        model_id,
        request.headers.get("authorization"),
        request.headers.get("x-goog-api-key"),
    )
    return _envelope_response(envelope)


def _trace_for_request(request: Request, virtual_key: VirtualKey) -> TraceContext:
    headers = {key.lower(): value for key, value in request.headers.items()}
    workspace = virtual_key.org_id or virtual_key.team_id
    return new_trace(
        request_id=request_id_from_state(request),
        headers=headers,
        key_id=virtual_key.key_id,
        authorization=request.headers.get("authorization"),
        workspace=workspace,
    )


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> Response:
    trace = _trace_for_request(request, virtual_key)
    route: Any = None
    primary_module: str | None = None
    lease: ConcurrencyLease | None = None
    try:
        payload = await _read_json_object(request)
        trace.take_request(payload)
        _validate_request(payload)
        try:
            body = ChatCompletionRequest.model_validate(payload)
        except ValidationError as exc:
            raise InvalidRequestError("invalid request body") from exc
        policy = parse_fidelity_policy(request.headers.get(FIDELITY_HEADER))
        allow, preference = parse_provider_controls(
            request.headers.get("x-og-provider"),
            request.headers.get("x-og-provider-order"),
        )
        enforce_workspace_active()
        resolved = None
        resolution_error: ModelNotFoundError | None = None
        try:
            resolved = resolve_model(
                body.model,
                provider_allow=allow,
                provider_order=preference,
            )
        except ModelNotFoundError as exc:
            resolution_error = exc
        if resolved is not None:
            if not key_can_access_model(virtual_key.models, resolved):
                raise PermissionDeniedError(f"model not allowed for this key: {body.model}")
        elif virtual_key.models is not None and body.model not in virtual_key.models:
            raise PermissionDeniedError(f"model not allowed for this key: {body.model}")

        if not virtual_key.is_within_budget():
            raise BudgetExceededError("budget exceeded")
        if resolution_error is not None:
            raise resolution_error
        assert resolved is not None

        # Multi-scope budget checks and concurrency caps run before provider
        # resolution, so a capped (402/403) or limited (429) key is refused
        # rather than 503 when the upstream key is unset.
        route, resolved_module = resolve_route(body.model)
        requested_body = body.model_dump()
        budget_ctx = LimitContext.from_auth(virtual_key, body.model)
        accepted_at = now_iso()
        evaluation = evaluate_request(
            budget_ctx,
            body.model,
            requested_body,
            route=route,
            resolved=resolved,
        )
        lease = acquire_concurrency(budget_ctx, evaluation.applicable_budgets)
        _enforce_rate_limit(virtual_key.key_id, virtual_key.rpm_limit)

        targets = resolved.targets
        primary_module = targets[0].module
        fallback_module = targets[1].module if len(targets) > 1 else None

        # Fidelity negotiation runs before provider dispatch, so strict
        # refusals (422) and invalid policy headers (400) are plain JSON even
        # for streaming requests.
        capabilities = capabilities_for(body.model, primary_module)
        negotiation = negotiate_request(requested_body, capabilities, policy)
        request_body = negotiation.body
        response_headers = dict(evaluation.headers)
        response_headers.update(negotiation.headers())
        if resolved.entry is not None and resolved.entry.trust == "unreviewed":
            response_headers["x-og-model-trust"] = "unreviewed"

        try:
            if _provider_requires_credential(primary_module) and not preflight_provider_credential(
                primary_module, workspace_id=virtual_key.workspace_id
            ):
                raise ProviderNotConfiguredError(primary_module)
        except ProviderNotConfiguredError as exc:
            raise to_gateway_error(exc) from exc

        structured_output = structured_output_requirement(request_body)

        if body.stream:
            cancel = threading.Event()
            stream = chat_stream_with_fallback(
                request_body,
                primary_module=primary_module,
                fallback_module=fallback_module,
                cancel=cancel,
                providers=targets,
                attempts=trace.attempts,
                workspace_id=virtual_key.workspace_id,
            )
            try:
                first_chunk = await _anext_or_none(stream)
            except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
                await stream.aclose()
                raise to_gateway_error(exc) from exc
            except (StreamFallbackError, RuntimeError) as exc:
                await stream.aclose()
                logger.warning(
                    "upstream_stream_failed_before_first_frame",
                    model=body.model,
                    primary=primary_module,
                    fallback=fallback_module,
                    error=str(exc),
                )
                raise _upstream_error() from exc

            def _log_mid_stream(exc: StreamFallbackError) -> None:
                logger.warning(
                    "upstream_stream_failed_mid_stream",
                    model=body.model,
                    primary=primary_module,
                    fallback=fallback_module,
                    on_fallback=exc.on_fallback,
                    error=str(exc.original),
                )

            relay_lease = lease
            lease = None
            return StreamingResponse(
                _relay_chat_stream(
                    stream,
                    first_chunk,
                    key_id=virtual_key.key_id,
                    model=body.model,
                    cancel=cancel,
                    on_mid_stream_error=_log_mid_stream,
                    structured_output=structured_output,
                    trace=trace,
                    route=route,
                    primary_module=primary_module,
                    budget_ctx=budget_ctx,
                    accepted_at=accepted_at,
                    resolved=resolved,
                    lease=relay_lease,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    **response_headers,
                },
            )

        try:
            envelope, used_module = await chat_with_fallback(
                request_body,
                primary_module=primary_module,
                fallback_module=fallback_module,
                providers=targets,
                attempts=trace.attempts,
                workspace_id=virtual_key.workspace_id,
            )
        except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
            raise to_gateway_error(exc) from exc
        except RuntimeError as exc:
            logger.warning(
                "upstream_chat_failed",
                model=body.model,
                primary=primary_module,
                fallback=fallback_module,
                error=str(exc),
            )
            raise _upstream_error() from exc

        if used_module != primary_module:
            logger.info(
                "chat_served_by_fallback",
                model=body.model,
                primary=primary_module,
                fallback=used_module,
            )
        usage = envelope.get("usage") or {}
        total_tokens = int(usage.get("total_tokens") or 0)
        record_usage_for(virtual_key.key_id, total_tokens)
        record_spend(
            budget_ctx,
            body.model,
            usage if isinstance(usage, dict) else {},
            route=route,
            resolved=resolved,
            used_module=used_module,
            accepted_at=accepted_at,
        )
        observe_tokens(body.model, total_tokens)
        failure = check_response_structured_output(structured_output, envelope)
        if failure is not None:
            raise structured_output_error(failure)
        trace.finish_success(
            result=envelope,
            route=route,
            provider=provider_name(used_module),
            primary_provider=provider_name(primary_module),
            usage=usage if isinstance(usage, dict) else None,
        )
        trace.submit()
        return JSONResponse(content=envelope, headers=response_headers)
    except Exception as exc:
        trace.finish_error(exc, route=route, primary_provider=provider_name(primary_module))
        trace.submit()
        raise
    finally:
        if lease is not None:
            lease.release()
            lease = None


class TraceRecordingToggle(BaseModel):
    enabled: bool


@app.get("/observability/status")
async def observability_status_endpoint() -> dict[str, Any]:
    return observability_status()


@app.get("/observability/traces")
async def observability_traces(
    limit: int = 50,
    session_id: str | None = None,
    project: str | None = None,
    model: str | None = None,
    outcome: str | None = None,
    status_code: int | None = None,
    _virtual_key: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    traces = list_traces(
        limit=limit,
        session_id=session_id,
        project=project,
        model=model,
        outcome=outcome,
        status_code=status_code,
    )
    return {"traces": traces, "count": len(traces)}


@app.get("/observability/traces/{request_id}")
async def observability_trace(
    request_id: str,
    _virtual_key: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    record = get_trace(request_id)
    if record is None:
        raise GatewayError("trace not found", code="not_found")
    return record


@app.get("/observability/sessions/{session_id}")
async def observability_session(
    session_id: str,
    limit: int = 200,
    _virtual_key: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    traces = session_traces(session_id, limit=limit)
    return {"session_id": session_id, "traces": traces, "count": len(traces)}


@app.post("/observability/trace-recording")
async def observability_trace_recording(
    payload: TraceRecordingToggle,
    _virtual_key: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    if not set_runtime_recording(payload.enabled):
        raise GatewayError(
            "trace recording is pinned by TRACE_ENABLED",
            code="setting_pinned",
        )
    return observability_status()


@app.get("/admin/v1/provider-credentials")
async def list_provider_credentials(
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        credentials = [item.to_dict() for item in service.list_credentials()]
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"credentials": credentials, "providers": service.provider_specs()}


@app.get("/admin/v1/provider-credentials/{name}")
async def get_provider_credential(
    name: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        summary = service.get_credential(name)
    except Exception as exc:
        raise _management_error(exc) from exc
    if summary is None:
        raise GatewayError("credential not found", code="not_found")
    return {"credential": summary.to_dict()}


@app.post("/admin/v1/provider-credentials")
async def create_provider_credential(
    body: CredentialCreateRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> JSONResponse:
    service = _credential_service()
    try:
        summary = service.save_credential(
            name=body.name,
            provider=body.provider,
            kind=body.kind,
            value=body.value,
            companion=body.companion,
        )
    except Exception as exc:
        raise _management_error(exc) from exc
    return JSONResponse(status_code=201, content={"credential": summary.to_dict()})


@app.put("/admin/v1/provider-credentials/{name}")
async def put_provider_credential(
    name: str,
    body: CredentialUpsertRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        summary = service.save_credential(
            name=name,
            provider=body.provider,
            kind=body.kind,
            value=body.value,
            companion=body.companion,
        )
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"credential": summary.to_dict()}


@app.delete("/admin/v1/provider-credentials/{name}")
async def delete_provider_credential(
    name: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        deleted = service.delete_credential(name)
        summary = service.get_credential(name)
    except Exception as exc:
        raise _management_error(exc) from exc
    return {
        "name": name,
        "deleted": deleted,
        "source": summary.source if summary is not None else "unset",
    }


@app.get("/admin/v1/provider-key-pools")
async def list_provider_key_pools(
    workspace_id: str | None = None,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        pools = service.key_pool_snapshots(workspace_id=workspace_id)
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"pools": pools}


@app.get("/admin/v1/workload-identities")
async def list_workload_identities(
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        principals = service.workload_identity_summaries()
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"principals": principals}


@app.get("/v1/limits")
async def get_limits(
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, Any]:
    """Every budget and rate limit reaching the calling key."""
    return limits_for_key(LimitContext.from_auth(virtual_key))


# ── Budgets and spend (minimal control endpoints, ADR-008 / #135) ──────────


@app.get("/admin/v1/budgets")
async def admin_list_budgets(
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    budgets = [budget.to_admin_dict() for budget in list_budgets()]
    return {"budgets": budgets, "count": len(budgets)}


@app.get("/admin/v1/budgets/{budget_id}")
async def admin_get_budget(
    budget_id: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    budget = get_budget(budget_id)
    if budget is None:
        raise GatewayError("budget not found", code="not_found")
    return {"budget": budget.to_admin_dict()}


@app.post("/admin/v1/budgets")
async def admin_create_budget(
    body: BudgetCreateRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> JSONResponse:
    budget = create_budget(
        scope=body.scope,
        target=body.target if body.target is not None else body.scope_id,
        limit_usd=body.limit_usd,
        window=body.window,
        on_limit=body.mode or body.on_limit,
        unknown_price=body.unknown_price,
        thresholds=body.thresholds,
        workspace_id=body.workspace_id,
        org_id=body.org_id,
        budget_id=body.id,
        metadata=body.metadata,
    )
    return JSONResponse(status_code=201, content={"budget": budget.to_admin_dict()})


@app.patch("/admin/v1/budgets/{budget_id}")
async def admin_update_budget(
    budget_id: str,
    body: BudgetUpdateRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    budget = update_budget(
        budget_id,
        limit_usd=body.limit_usd,
        on_limit=body.mode or body.on_limit,
        unknown_price=body.unknown_price,
        thresholds=body.thresholds,
        window=body.window,
        target=body.target,
        workspace_id=body.workspace_id,
        org_id=body.org_id,
    )
    return {"budget": budget.to_admin_dict()}


@app.delete("/admin/v1/budgets/{budget_id}")
async def admin_delete_budget(
    budget_id: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    deleted = delete_budget(budget_id)
    if not deleted:
        raise GatewayError("budget not found", code="not_found")
    return {"id": budget_id, "deleted": True}


@app.get("/admin/v1/spend")
async def admin_spend_report(
    key_id: str | None = None,
    person_id: str | None = None,
    model: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 200,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    return spend_report(
        key_id=key_id,
        person_id=person_id,
        model=model,
        workspace_id=workspace_id,
        org_id=org_id,
        since=since,
        until=until,
        limit=limit,
    )


@app.post("/admin/v1/spend/reprice")
async def admin_reprice_spend(
    body: RepriceRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    updated = reprice_unknown_spend(body.model, body.input_price_per_1k, body.output_price_per_1k)
    return {"model": body.model, "updated": updated}


# ── Alerts inbox, channels and delivery (ADR-008 / #136) ────────────────────


def _alert_listing(
    virtual_key: VirtualKey,
    *,
    unread_only: bool,
    limit: int,
) -> dict[str, Any]:
    actor = Actor.from_auth(virtual_key)
    alerts = list_visible_alerts(actor, only_unread=unread_only, limit=limit)
    return {"alerts": alerts, "count": len(alerts), "unread_count": unread_count(actor)}


@app.get("/v1/alerts")
async def list_alerts_endpoint(
    unread_only: bool = False,
    unread: bool | None = None,
    limit: int = 100,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, Any]:
    return _alert_listing(
        virtual_key,
        unread_only=bool(unread_only or unread),
        limit=limit,
    )


@app.get("/v1/alerts/unread-count")
async def unread_count_endpoint(
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, int]:
    return {"unread_count": unread_count(Actor.from_auth(virtual_key))}


@app.post("/v1/alerts/{alert_id}/read")
async def mark_alert_read_endpoint(
    alert_id: str,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, Any]:
    alert = mark_alert_read(alert_id, Actor.from_auth(virtual_key))
    return {"alert": alert}


@app.post("/v1/alerts/read-all")
async def mark_all_alerts_read_endpoint(
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, Any]:
    marked = mark_all_alerts_read(Actor.from_auth(virtual_key))
    return {"marked": marked}


@app.get("/admin/v1/alerts")
async def admin_list_alerts_endpoint(
    unread_only: bool = False,
    unread: bool | None = None,
    limit: int = 100,
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    return _alert_listing(
        admin,
        unread_only=bool(unread_only or unread),
        limit=limit,
    )


@app.get("/admin/v1/alerts/unread-count")
async def admin_unread_count_endpoint(
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, int]:
    return {"unread_count": unread_count(Actor.from_auth(admin))}


@app.post("/admin/v1/alerts/{alert_id}/read")
async def admin_mark_alert_read_endpoint(
    alert_id: str,
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    alert = mark_alert_read(alert_id, Actor.from_auth(admin))
    return {"alert": alert}


@app.post("/admin/v1/alerts/read-all")
async def admin_mark_all_alerts_read_endpoint(
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    marked = mark_all_alerts_read(Actor.from_auth(admin))
    return {"marked": marked}


@app.post("/admin/v1/alerts/evaluate")
async def admin_evaluate_alerts(
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    created = evaluate_alerts()
    processed = process_due_deliveries()
    return {"created": created, "created_count": len(created), "processed": len(processed)}


@app.get("/admin/v1/alert-channels")
async def admin_list_alert_channels(
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    channels = list_channels()
    return {"channels": channels, "count": len(channels)}


@app.get("/admin/v1/alert-channels/{channel_id}")
async def admin_get_alert_channel(
    channel_id: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    summary = get_channel_summary(channel_id)
    if summary is None:
        raise GatewayError("alert channel not found", code="not_found")
    return {"channel": summary}


@app.post("/admin/v1/alert-channels")
async def admin_create_alert_channel(
    body: AlertChannelCreateRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> JSONResponse:
    config = dict(body.config or {})
    email = body.to if body.to is not None else body.email
    if email is not None:
        config["to"] = email
    webhook = body.webhook_url if body.webhook_url is not None else body.url
    if webhook is not None:
        config["webhook_url"] = webhook
    if body.channel is not None:
        config["channel"] = body.channel
    summary = create_channel(
        name=body.name,
        kind=body.kind,
        config=config,
        recipient_role=body.recipient_role,
        workspace_id=body.workspace_id,
        org_id=body.org_id,
        channel_id=body.id,
    )
    return JSONResponse(status_code=201, content={"channel": summary})


@app.patch("/admin/v1/alert-channels/{channel_id}")
async def admin_update_alert_channel(
    channel_id: str,
    body: AlertChannelUpdateRequest,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    summary = update_channel(
        channel_id,
        name=body.name,
        config=body.config,
        recipient_role=body.recipient_role,
        workspace_id=body.workspace_id,
        org_id=body.org_id,
    )
    return {"channel": summary}


@app.delete("/admin/v1/alert-channels/{channel_id}")
async def admin_delete_alert_channel(
    channel_id: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    deleted = delete_channel(channel_id)
    if not deleted:
        raise GatewayError("alert channel not found", code="not_found")
    return {"id": channel_id, "deleted": True}


@app.post("/admin/v1/alert-channels/{channel_id}/test")
async def admin_test_alert_channel(
    channel_id: str,
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    return test_send(admin.key_id, channel_id=channel_id)


@app.post("/admin/v1/alert-channels/test-send")
@app.post("/admin/v1/alerts/test-send")
async def admin_test_send(
    body: AlertTestSendRequest,
    admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    channel_id = body.channel_id
    if (
        channel_id is None
        and body.channel
        and (body.kind is None or body.channel.startswith(("ch_", "env:")))
    ):
        channel_id = body.channel
    return test_send(
        admin.key_id,
        kind=body.kind,
        to=body.to or body.email or body.recipient,
        webhook_url=body.webhook_url or body.url,
        channel_id=channel_id,
    )


@app.get("/admin/v1/alert-deliveries")
async def admin_list_deliveries(
    alert_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    deliveries = list_deliveries(alert_id=alert_id, status=status, limit=limit)
    return {"deliveries": deliveries, "count": len(deliveries)}


@app.post("/admin/v1/alert-deliveries/process")
async def admin_process_deliveries(
    force: bool = False,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    processed = process_due_deliveries(force=force)
    return {"processed": processed, "count": len(processed)}


@app.post("/admin/v1/alert-deliveries/{delivery_id}/retry")
async def admin_retry_delivery(
    delivery_id: str,
    _admin: VirtualKey = Depends(get_admin_key),
) -> dict[str, Any]:
    delivery = attempt_delivery(delivery_id)
    return {"delivery": delivery}


async def _alert_worker_loop() -> None:
    while True:
        settings = get_settings()
        interval = max(0.05, float(settings.alert_eval_interval_seconds))
        await asyncio.sleep(interval)
        try:
            from opengateway.alerts import worker_tick

            await asyncio.to_thread(worker_tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("alert worker tick failed", exc_info=True)


def _upstream_error() -> GatewayError:
    return GatewayError("upstream provider error", code="upstream_error")


def cli() -> None:
    """CLI entry point for `opengateway` command."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "opengateway.main:app",
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
        reload=settings.debug,
    )
