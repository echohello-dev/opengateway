from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import threading
import time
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
    list_deliveries,
    list_visible_alerts,
    mark_alert_read,
    mark_all_alerts_read,
    process_due_deliveries,
    test_send,
    unread_count,
    update_channel,
)
from opengateway.audit import list_audit_events, record_audit_event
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
    release_reservation,
    reprice_unknown_spend,
    spend_report,
    update_budget,
)
from opengateway.capabilities import capabilities_for_targets
from opengateway.catalogue import (
    enforce_workspace_active,
    key_can_access_model,
    parse_provider_controls,
    resolve_model,
)
from opengateway.config import get_settings, validate_startup_security
from opengateway.control_plane.auth import require_scope
from opengateway.control_plane.principal import AdminPrincipal
from opengateway.control_plane.routes import router as control_plane_router
from opengateway.control_plane.scim_routes import router as scim_router
from opengateway.dashboard.routes import router as dashboard_router
from opengateway.dialects import anthropic as anthropic_dialect
from opengateway.dialects import gemini as gemini_dialect
from opengateway.dialects import responses as responses_dialect
from opengateway.dialects.auth import (
    authenticate_anthropic,
    authenticate_gemini,
    authenticate_openai,
    parse_anthropic_beta,
    validate_anthropic_version,
)
from opengateway.dialects.pipeline import (
    count_input_tokens,
    dialect_error_body,
    dialect_stream_frames,
    execute_unary,
    open_dialect_stream,
    prepare_dialect_request,
    record_count_tokens_trace,
    save_responses_history,
)
from opengateway.errors import (
    UPSTREAM_MESSAGE,
    BudgetExceededError,
    GatewayError,
    GuardrailBlockedError,
    InvalidApiKeyError,
    InvalidRequestError,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderAdapterMissingError,
    ReviewRequiredError,
    UpstreamError,
    code_for_status,
    openai_error_body,
    retry_headers,
    stream_error_frame,
    to_gateway_error,
    upstream_envelope,
    upstream_error_code,
)
from opengateway.failover import MAX_ATTEMPTS_HEADER, parse_max_attempts_header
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
from opengateway.guardrails import (
    apply_stream_output_guardrails,
    run_input_guardrails,
    run_output_guardrails,
)
from opengateway.guardrails_routes import router as guardrails_router
from opengateway.ingest import ingest_otlp_payload
from opengateway.log_setup import configure_logging, uvicorn_log_level
from opengateway.metrics import HttpMetricsMiddleware, observe_tokens, render_metrics
from opengateway.mojo_bridge.chat import (
    _enforce_rate_limit,
    _enforce_tpm_limit,
    _validate_request,
)
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.dialects import (
    handle_gemini_files_request,
    handle_responses_not_found,
)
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
from opengateway.request_log import log_chat_outcome
from opengateway.request_validation import (
    json_content_types,
    parse_json_bytes,
    read_body_limited,
)
from opengateway.request_validation import read_json_object as read_json_object_limited
from opengateway.router import ProviderNotConfiguredError, Router
from opengateway.sse import format_data_event
from opengateway.traces import (
    TraceContext,
    get_trace,
    list_traces,
    new_trace,
    observability_status,
    provider_name,
    recording_enabled,
    request_id_from_state,
    session_traces,
    set_runtime_recording,
)
from opengateway.usage import response_usage_headers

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
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> VirtualKey:
    """Management endpoints accept admin/root keys only, never inference keys."""
    ingest_token = get_settings().trace_ingest_token
    if ingest_token:
        raw_auth = request.headers.get("authorization", "")
        supplied = raw_auth[7:].strip() if raw_auth.lower().startswith("bearer ") else None
        if supplied and hmac.compare_digest(supplied, ingest_token):
            raise InvalidApiKeyError("trace ingest token is write-only")
    if not virtual_key.is_admin:
        raise PermissionDeniedError("admin key required")
    return virtual_key


async def get_ingest_token(request: Request) -> None:
    """Authenticate the write-only OTLP ingest token.

    Ingest is available only while trace recording is enabled; while
    recording is off the route behaves as not found. The token is only
    ever accepted on the write endpoint, never on read routes.
    """
    settings = get_settings()
    if not recording_enabled(settings):
        raise GatewayError("trace ingest is disabled", code="not_found")
    configured = settings.trace_ingest_token
    if not configured:
        raise InvalidApiKeyError("trace ingest token is not configured")
    raw_auth = request.headers.get("authorization", "")
    supplied = raw_auth[7:].strip() if raw_auth.lower().startswith("bearer ") else None
    if not supplied:
        supplied = request.headers.get("x-og-ingest-token")
    if not supplied or not hmac.compare_digest(supplied, configured):
        raise InvalidApiKeyError("invalid trace ingest token")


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
    reservation_id: str | None = None,
    request_body: dict[str, Any] | None = None,
    started: float | None = None,
) -> AsyncGenerator[str, None]:
    """Forward upstream chunks as SSE and always settle consumed usage.

    Client disconnect (``GeneratorExit`` or task cancellation) keeps the
    trace outcome ``cancelled`` but still records token/dollar accounting:
    the last observed usage if any, otherwise a conservative estimate from
    prompt size and streamed deltas.
    """
    from opengateway.usage import extract_completion_delta, settle_stream_usage

    if started is None:
        started = time.perf_counter()
    total_tokens = 0
    usage: dict[str, int] = {}
    client_gone = False
    stream_failed = False
    content_parts: list[str] = []
    completion_parts: list[str] = []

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
        piece = extract_completion_delta(chunk)
        if piece:
            completion_parts.append(piece)
        if trace is not None:
            trace.capture_stream_chunk(chunk)

    try:
        try:

            def guard_chunk(chunk: str) -> str:
                guarded, blocked = apply_stream_output_guardrails(
                    chunk,
                    model=model,
                    workspace=(trace.record.get("workspace") if trace is not None else None),
                    trace=trace,
                    key_id=key_id,
                    request_id=(trace.request_id if trace is not None else None),
                )
                if blocked is not None:
                    raise blocked
                return guarded

            if first_chunk is not None:
                first_chunk = guard_chunk(first_chunk)
                note(first_chunk)
                piece = extract_stream_delta_content(first_chunk)
                if piece:
                    content_parts.append(piece)
                yield format_data_event(first_chunk)
                async for chunk in stream:
                    chunk = guard_chunk(chunk)
                    note(chunk)
                    piece = extract_stream_delta_content(chunk)
                    if piece:
                        content_parts.append(piece)
                    yield format_data_event(chunk)
        except GuardrailBlockedError as exc:
            stream_failed = True
            if trace is not None:
                trace.finish_error(
                    exc,
                    status_code=200,
                    route=route,
                    provider=_stream_provider(trace),
                    primary_provider=provider_name(primary_module),
                )
            yield stream_error_frame(exc)
            return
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
            code = upstream_error_code(exc.original)
            yield format_data_event(json.dumps(upstream_envelope(code)))
            yield "data: [DONE]\n\n"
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
        observed = dict(usage)
        if total_tokens and not observed:
            observed["total_tokens"] = total_tokens
        settled_usage, metadata = settle_stream_usage(
            request_body or {},
            "".join(completion_parts),
            observed,
            cancelled=client_gone,
            failed=stream_failed and not client_gone,
        )
        settled_total = int(settled_usage.get("total_tokens") or 0)
        record_usage_for(key_id, settled_total)
        observe_tokens(model, settled_total)
        log_chat_outcome(
            key_id=key_id,
            model=model,
            status=200,
            started=started,
            stream=True,
            usage=settled_usage,
            route=route,
        )
        if budget_ctx is not None and settled_total > 0:
            record_spend(
                budget_ctx,
                model,
                settled_usage,
                route=route,
                resolved=resolved,
                accepted_at=accepted_at,
                metadata=metadata,
                reservation_id=reservation_id,
            )
            reservation_id = None
        if reservation_id:
            release_reservation(reservation_id)
            reservation_id = None
        if lease is not None:
            lease.release()
        if trace is not None:
            if client_gone:
                trace.finish_cancelled(usage=settled_usage)
            elif not stream_failed:
                trace.finish_success(
                    route=route,
                    provider=_stream_provider(trace),
                    primary_provider=provider_name(primary_module),
                    usage=settled_usage,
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
_response_purge_task: asyncio.Task[None] | None = None
_retention_task: asyncio.Task[None] | None = None


def run_retention_sweep(now: float | None = None) -> dict[str, int]:
    """Sweep trace and audit stores regardless of whether new writes arrive."""
    from opengateway.audit import sweep_retention as sweep_audit_retention
    from opengateway.traces import sweep_retention as sweep_trace_retention

    return {
        "traces": sweep_trace_retention(now=now),
        "audit": sweep_audit_retention(now=now),
    }


async def _retention_loop() -> None:
    while True:
        settings = get_settings()
        interval = max(1.0, float(settings.retention_sweep_interval_seconds))
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(run_retention_sweep)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("retention sweep tick failed", exc_info=True)


async def _response_purge_loop() -> None:
    while True:
        settings = get_settings()
        interval = max(1.0, float(settings.response_store_purge_interval_seconds))
        await asyncio.sleep(interval)
        try:
            from opengateway.response_store import purge_expired_responses

            await asyncio.to_thread(purge_expired_responses, force=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("response store purge tick failed", exc_info=True)


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    global _alert_worker_task, _response_purge_task, _retention_task
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_startup_security(settings)
    with contextlib.suppress(Exception):
        await asyncio.to_thread(run_retention_sweep)
    if settings.retention_sweep_interval_seconds > 0:
        _retention_task = asyncio.create_task(_retention_loop())
    if settings.alert_eval_interval_seconds > 0:
        _alert_worker_task = asyncio.create_task(_alert_worker_loop())
    if settings.response_store_purge_interval_seconds > 0:
        from opengateway.response_store import purge_expired_responses

        with contextlib.suppress(Exception):
            await asyncio.to_thread(purge_expired_responses, force=True)
        _response_purge_task = asyncio.create_task(_response_purge_loop())
    try:
        yield
    finally:
        for attr in ("_alert_worker_task", "_response_purge_task", "_retention_task"):
            task = globals().get(attr)
            globals()[attr] = None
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
app.include_router(control_plane_router)
app.include_router(scim_router)
app.include_router(dashboard_router)
app.include_router(guardrails_router)


def gateway_error_response(error: GatewayError) -> JSONResponse:
    """Same body and headers as the Mojo bridge's ``error_response``.

    ``review_required`` errors additionally carry the review payload and
    digest both inside ``error`` and at the top level.
    """
    body = openai_error_body(error)
    headers = retry_headers(error)
    if isinstance(error, ReviewRequiredError):
        body["error"]["review"] = error.review
        body["error"]["digest"] = error.digest
        body["review"] = error.review
        body["digest"] = error.digest
        headers["x-og-review-digest"] = error.digest
    return JSONResponse(
        status_code=error.status,
        content=body,
        headers=headers,
    )


def _error_dialect_for_request(request: Request) -> str:
    headers = request.headers
    path = _raw_path(request)
    if headers.get("x-goog-api-key"):
        return "gemini"
    if path.startswith(("/upload/", "/v1/files")):
        return "gemini"
    if path.startswith("/v1/models/") and ":" in path:
        return "gemini"
    if path.startswith("/v1/messages"):
        return "anthropic"
    return "openai"


@app.exception_handler(GatewayError)
async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
    dialect = _error_dialect_for_request(request)
    if dialect == "openai":
        return gateway_error_response(exc)
    return JSONResponse(
        status_code=exc.status,
        content=dialect_error_body(exc, dialect, request_id_from_state(request)),
        headers=retry_headers(exc),
    )


@app.exception_handler(UpstreamError)
async def upstream_error_handler(_request: Request, exc: UpstreamError) -> JSONResponse:
    code = upstream_error_code(exc)
    return JSONResponse(
        status_code=502,
        content=upstream_envelope(code),
        headers={
            "x-og-error-code": code,
            "x-should-retry": "true",
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Framework errors (404 route, 405 method) get a coded envelope too."""
    message = exc.detail if isinstance(exc.detail, str) and exc.detail else "invalid request"
    error = GatewayError(message, code=code_for_status(exc.status_code))
    dialect = _error_dialect_for_request(request)
    if dialect == "openai":
        response = gateway_error_response(error)
    else:
        response = JSONResponse(
            status_code=error.status,
            content=dialect_error_body(error, dialect, request_id_from_state(request)),
            headers=retry_headers(error),
        )
    response.status_code = exc.status_code
    for name, value in (exc.headers or {}).items():
        response.headers[name] = value
    return response


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Read a bounded JSON object. Auth has already run, matching the bridge order."""
    return await read_json_object_limited(request)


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
    raw_path = _raw_path(request)
    if ":" in raw_path:
        return await _gemini_endpoint(request)
    envelope = handle_get_model(
        model_id,
        request.headers.get("authorization"),
        request.headers.get("x-goog-api-key"),
    )
    return _envelope_response(envelope)


def _raw_path(request: Request) -> str:
    raw = request.scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("latin-1")
    return request.url.path


def _raw_url(request: Request) -> str:
    path = _raw_path(request)
    query = request.scope.get("query_string", b"")
    if isinstance(query, (bytes, bytearray)):
        query_text = bytes(query).decode("latin-1")
    else:
        query_text = str(query)
    return f"{path}?{query_text}" if query_text else path


def _trace_for_request(request: Request, virtual_key: VirtualKey) -> TraceContext:
    headers = {key.lower(): value for key, value in request.headers.items()}
    workspace = virtual_key.workspace_id or virtual_key.org_id or virtual_key.team_id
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
    started = time.perf_counter()
    trace = _trace_for_request(request, virtual_key)
    route: Any = None
    primary_module: str | None = None
    lease: ConcurrencyLease | None = None
    reservation_id: str | None = None
    log_model = ""
    log_stream = False
    try:
        payload = await _read_json_object(request)
        raw_model = payload.get("model")
        if isinstance(raw_model, str):
            log_model = raw_model
        log_stream = payload.get("stream") is True
        trace.take_request(payload)
        _validate_request(payload)
        payload = run_input_guardrails(
            payload,
            model=str(payload.get("model")),
            workspace=virtual_key.workspace_id,
            trace=trace,
            key_id=virtual_key.key_id,
            request_id=request_id_from_state(request),
        )
        try:
            body = ChatCompletionRequest.model_validate(payload)
        except ValidationError as exc:
            raise InvalidRequestError("invalid request body") from exc
        log_model = body.model
        log_stream = body.stream
        policy = parse_fidelity_policy(request.headers.get(FIDELITY_HEADER))
        allow, preference = parse_provider_controls(
            request.headers.get("x-og-provider"),
            request.headers.get("x-og-provider-order"),
        )
        max_attempts = parse_max_attempts_header(request.headers.get("x-og-max-attempts"))
        enforce_workspace_active(workspace_id=virtual_key.workspace_id)
        resolved = None
        resolution_error: ModelNotFoundError | None = None
        try:
            resolved = resolve_model(
                body.model,
                provider_allow=allow,
                provider_order=preference,
                request_body=payload,
                key_models=virtual_key.models,
                workspace_id=virtual_key.workspace_id,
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
        reservation_id = evaluation.reservation_id
        lease = acquire_concurrency(budget_ctx, evaluation.applicable_budgets)
        _enforce_rate_limit(virtual_key.key_id, virtual_key.rpm_limit)
        _enforce_tpm_limit(
            virtual_key.key_id,
            virtual_key.tpm_limit,
            requested_body,
            route=route,
        )

        targets = resolved.targets
        primary_module = targets[0].module
        fallback_module = targets[1].module if len(targets) > 1 else None

        # Fidelity negotiation runs before provider dispatch, so strict
        # refusals (422) and invalid policy headers (400) are plain JSON even
        # for streaming requests.
        capabilities = capabilities_for_targets(resolved.selected_model or body.model, targets)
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
                max_attempts=max_attempts,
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
                if isinstance(exc, StreamFallbackError):
                    raise UpstreamError(
                        UPSTREAM_MESSAGE, upstream_error_code(exc.original)
                    ) from exc
                if isinstance(exc, UpstreamError):
                    raise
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
            relay_reservation = reservation_id
            reservation_id = None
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
                    reservation_id=relay_reservation,
                    request_body=request_body,
                    started=started,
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
                max_attempts=max_attempts,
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
            if isinstance(exc, UpstreamError):
                raise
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
            reservation_id=reservation_id,
        )
        reservation_id = None
        observe_tokens(body.model, total_tokens)
        failure = check_response_structured_output(structured_output, envelope)
        if failure is not None:
            raise structured_output_error(failure)
        envelope = run_output_guardrails(
            envelope,
            model=body.model,
            workspace=virtual_key.workspace_id,
            trace=trace,
            key_id=virtual_key.key_id,
            request_id=request_id_from_state(request),
        )
        response_headers.update(response_usage_headers(route, usage))
        trace.finish_success(
            result=envelope,
            route=route,
            provider=provider_name(used_module),
            primary_provider=provider_name(primary_module),
            usage=usage if isinstance(usage, dict) else None,
        )
        trace.submit()
        log_chat_outcome(
            key_id=virtual_key.key_id,
            model=body.model,
            status=200,
            started=started,
            stream=False,
            usage=usage if isinstance(usage, dict) else None,
            route=route,
        )
        return JSONResponse(content=envelope, headers=response_headers)
    except Exception as exc:
        trace.finish_error(exc, route=route, primary_provider=provider_name(primary_module))
        trace.submit()
        if isinstance(exc, GatewayError):
            log_status = exc.status
        elif isinstance(exc, UpstreamError):
            log_status = 502
        elif isinstance(exc, PermissionError):
            log_status = 403
        elif isinstance(exc, ValueError):
            log_status = 400
        else:
            log_status = 500
        log_chat_outcome(
            key_id=virtual_key.key_id,
            model=log_model,
            status=log_status,
            started=started,
            stream=log_stream,
            usage=None,
            route=route,
        )
        raise
    finally:
        if reservation_id:
            release_reservation(reservation_id)
            reservation_id = None
        if lease is not None:
            lease.release()
            lease = None


# ── Multi-dialect endpoints (ADR-004, issues #128-#130) ─────────────────────


def _dialect_error_json(
    exc: BaseException, dialect: str, request_id: str | None = None
) -> JSONResponse:
    error = to_gateway_error(exc)
    return JSONResponse(
        status_code=error.status,
        content=dialect_error_body(error, dialect, request_id),
        headers=retry_headers(error),
    )


def _dialect_trace(request: Request, auth: Any, authorization: str | None) -> TraceContext:
    headers = {key.lower(): value for key, value in request.headers.items()}
    workspace = (
        getattr(auth, "workspace_id", None)
        or getattr(auth, "org_id", None)
        or getattr(auth, "team_id", None)
    )
    return new_trace(
        request_id=request_id_from_state(request),
        headers=headers,
        key_id=str(auth.key_id),
        authorization=authorization,
        workspace=workspace,
    )


def _header_map(request: Request) -> dict[str, str]:
    return {key.lower(): value for key, value in request.headers.items()}


def _finish_trace_error(trace: TraceContext, exc: BaseException) -> None:
    if not getattr(trace, "_submitted", False):
        trace.finish_error(to_gateway_error(exc))
        trace.submit()


@app.post("/v1/responses")
async def responses_endpoint(request: Request) -> Response:
    request_id = request_id_from_state(request)
    headers = _header_map(request)
    try:
        auth = authenticate_openai(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "openai", request_id)
    trace = _dialect_trace(request, auth, headers.get("authorization"))
    try:
        payload = await _read_json_object(request)
        trace.take_request(payload)
        parsed = responses_dialect.parse_responses_request(payload)
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=request.headers.get(FIDELITY_HEADER),
            provider_header=request.headers.get("x-og-provider"),
            provider_order_header=request.headers.get("x-og-provider-order"),
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=request.headers.get(MAX_ATTEMPTS_HEADER),
            trace=trace,
        )
        if parsed.stream:
            translator = responses_dialect.ResponsesStreamTranslator(parsed)
            opened = await open_dialect_stream(prepared, trace)
            return StreamingResponse(
                dialect_stream_frames(prepared, translator, trace, opened=opened),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    **prepared.response_headers,
                },
            )
        envelope = await execute_unary(prepared, trace)
        result = responses_dialect.response_from_chat(envelope, parsed)
        save_responses_history(prepared, responses_dialect.history_message_from_chat(envelope))
        return JSONResponse(content=result, headers=prepared.response_headers)
    except Exception as exc:
        _finish_trace_error(trace, exc)
        return _dialect_error_json(exc, "openai", request_id)


@app.api_route(
    "/v1/responses/{rest:path}",
    methods=["GET", "DELETE", "POST", "PUT", "PATCH"],
)
async def responses_stored_not_found(rest: str, request: Request) -> Response:
    headers = _header_map(request)
    envelope = handle_responses_not_found(request_id_from_state(request), headers=headers)
    return _envelope_response(envelope)


async def _handle_messages_fastapi(request: Request, *, count_tokens: bool) -> Response:
    request_id = request_id_from_state(request)
    headers = _header_map(request)
    try:
        auth = authenticate_anthropic(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "anthropic", request_id)
    trace = _dialect_trace(
        request,
        auth,
        headers.get("authorization") or headers.get("x-api-key"),
    )
    try:
        validate_anthropic_version(headers)
        beta = parse_anthropic_beta(headers)
        payload = await _read_json_object(request)
        trace.take_request(payload)
        parsed = anthropic_dialect.parse_anthropic_request(payload, count_tokens=count_tokens)
        parsed.metadata["anthropic_beta"] = beta
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=request.headers.get(FIDELITY_HEADER),
            provider_header=request.headers.get("x-og-provider"),
            provider_order_header=request.headers.get("x-og-provider-order"),
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=request.headers.get(MAX_ATTEMPTS_HEADER),
            trace=trace,
        )
        if count_tokens:
            tokens = count_input_tokens(prepared)
            record_count_tokens_trace(prepared, trace, tokens)
            return JSONResponse(
                content={"input_tokens": tokens},
                headers=prepared.response_headers,
            )
        if parsed.stream:
            translator = anthropic_dialect.AnthropicStreamTranslator(parsed)
            opened = await open_dialect_stream(prepared, trace)
            return StreamingResponse(
                dialect_stream_frames(prepared, translator, trace, opened=opened),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    **prepared.response_headers,
                },
            )
        envelope = await execute_unary(prepared, trace)
        result = anthropic_dialect.anthropic_message_from_chat(envelope, parsed)
        return JSONResponse(content=result, headers=prepared.response_headers)
    except Exception as exc:
        _finish_trace_error(trace, exc)
        return _dialect_error_json(exc, "anthropic", request_id)


@app.post("/v1/messages")
async def messages_endpoint(request: Request) -> Response:
    return await _handle_messages_fastapi(request, count_tokens=False)


@app.post("/v1/messages/count_tokens")
async def messages_count_tokens_endpoint(request: Request) -> Response:
    return await _handle_messages_fastapi(request, count_tokens=True)


@app.api_route(
    "/v1/messages/{rest:path}",
    methods=["GET", "DELETE", "PUT", "PATCH"],
)
async def messages_not_found(rest: str, request: Request) -> Response:
    request_id = request_id_from_state(request)
    try:
        authenticate_anthropic(_header_map(request))
    except Exception as exc:
        return _dialect_error_json(exc, "anthropic", request_id)
    return _dialect_error_json(
        GatewayError("Not Found", code="not_found"),
        "anthropic",
        request_id,
    )


async def _gemini_endpoint(request: Request) -> Response:
    request_id = request_id_from_state(request)
    headers = _header_map(request)
    try:
        auth = authenticate_gemini(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "gemini", request_id)
    trace = _dialect_trace(request, auth, headers.get("x-goog-api-key"))
    try:
        model, gemini_method = gemini_dialect.parse_gemini_path(_raw_path(request))
        query = request.scope.get("query_string", b"")
        query_text = (
            bytes(query).decode("latin-1") if isinstance(query, (bytes, bytearray)) else str(query)
        )
        gemini_dialect.validate_gemini_query(gemini_method, query_text)
        if request.method != "POST":
            raise GatewayError("Method Not Allowed", code="method_not_allowed")
        payload = await _read_json_object(request)
        trace.take_request(payload)
        parsed = gemini_dialect.parse_gemini_request(payload, model=model, method=gemini_method)
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=request.headers.get(FIDELITY_HEADER),
            provider_header=request.headers.get("x-og-provider"),
            provider_order_header=request.headers.get("x-og-provider-order"),
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=request.headers.get(MAX_ATTEMPTS_HEADER),
            trace=trace,
        )
        if gemini_method == "countTokens":
            tokens = count_input_tokens(prepared)
            record_count_tokens_trace(prepared, trace, tokens)
            return JSONResponse(
                content={"totalTokens": tokens},
                headers=prepared.response_headers,
            )
        if gemini_method == "streamGenerateContent":
            translator = gemini_dialect.GeminiStreamTranslator(parsed)
            opened = await open_dialect_stream(prepared, trace)
            return StreamingResponse(
                dialect_stream_frames(prepared, translator, trace, opened=opened),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    **prepared.response_headers,
                },
            )
        envelope = await execute_unary(prepared, trace)
        result = gemini_dialect.gemini_response_from_chat(envelope, parsed)
        return JSONResponse(content=result, headers=prepared.response_headers)
    except Exception as exc:
        _finish_trace_error(trace, exc)
        return _dialect_error_json(exc, "gemini", request_id)


@app.post("/v1/models/{model_id:path}")
async def gemini_generate(model_id: str, request: Request) -> Response:
    return await _gemini_endpoint(request)


@app.api_route(
    "/v1/models/{model_id:path}",
    methods=["DELETE", "PUT", "PATCH"],
)
async def gemini_unsupported_model_method(model_id: str, request: Request) -> Response:
    return await _gemini_endpoint(request)


@app.post("/v1/models")
async def gemini_models_post_not_found(request: Request) -> Response:
    headers = _header_map(request)
    try:
        authenticate_gemini(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "gemini", request_id_from_state(request))
    return _dialect_error_json(
        GatewayError("Not Found", code="not_found"),
        "gemini",
        request_id_from_state(request),
    )


async def _gemini_files_endpoint(request: Request) -> Response:
    request_id = request_id_from_state(request)
    headers = _header_map(request)
    try:
        authenticate_gemini(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "gemini", request_id)
    settings = get_settings()
    upload_limit = max(
        int(settings.max_json_body_bytes),
        int(settings.gemini_files_max_file_bytes) * 2 + 1024 * 1024,
    )
    body = await read_body_limited(request, limit=upload_limit)
    envelope = handle_gemini_files_request(
        request.method,
        _raw_url(request),
        body,
        x_goog_api_key=headers.get("x-goog-api-key"),
        content_type=headers.get("content-type"),
        request_id=request_id,
        headers=headers,
    )
    return _envelope_response(envelope)


@app.post("/upload/v1beta/files")
async def upload_gemini_files_beta(request: Request) -> Response:
    return await _gemini_files_endpoint(request)


@app.post("/upload/v1/files")
async def upload_gemini_files(request: Request) -> Response:
    return await _gemini_files_endpoint(request)


@app.api_route(
    "/upload/{rest:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
)
async def gemini_upload_other(rest: str, request: Request) -> Response:
    headers = _header_map(request)
    try:
        authenticate_gemini(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "gemini", request_id_from_state(request))
    return _dialect_error_json(
        GatewayError("Not Found", code="not_found"),
        "gemini",
        request_id_from_state(request),
    )


@app.get("/v1/files")
async def gemini_files_list(request: Request) -> Response:
    return await _gemini_files_endpoint(request)


@app.get("/v1/files/{name:path}")
async def gemini_files_get(name: str, request: Request) -> Response:
    return await _gemini_files_endpoint(request)


@app.delete("/v1/files/{name:path}")
async def gemini_files_delete(name: str, request: Request) -> Response:
    return await _gemini_files_endpoint(request)


@app.api_route(
    "/v1/files/{name:path}",
    methods=["POST", "PUT", "PATCH"],
)
async def gemini_files_other(name: str, request: Request) -> Response:
    headers = _header_map(request)
    try:
        authenticate_gemini(headers)
    except Exception as exc:
        return _dialect_error_json(exc, "gemini", request_id_from_state(request))
    return _dialect_error_json(
        GatewayError("Not Found", code="not_found"),
        "gemini",
        request_id_from_state(request),
    )


class TraceRecordingToggle(BaseModel):
    enabled: bool


@app.get("/observability/status")
async def observability_status_endpoint() -> dict[str, Any]:
    return observability_status()


def _filter_traces_for_principal(
    traces: list[dict[str, Any]], principal: AdminPrincipal
) -> list[dict[str, Any]]:
    allowed = _accessible_workspaces(principal)
    if allowed is None:
        return traces
    return [trace for trace in traces if trace.get("workspace") in allowed]


@app.get("/observability/traces")
async def observability_traces(
    limit: int = 50,
    session_id: str | None = None,
    project: str | None = None,
    model: str | None = None,
    outcome: str | None = None,
    status_code: int | None = None,
    principal: AdminPrincipal = Depends(require_scope("observability:read")),
) -> dict[str, Any]:
    allowed = _accessible_workspaces(principal)
    effective_limit = max(1, min(int(limit), 1000))
    traces = list_traces(
        limit=1000 if allowed is not None else effective_limit,
        session_id=session_id,
        project=project,
        model=model,
        outcome=outcome,
        status_code=status_code,
    )
    traces = _filter_traces_for_principal(traces, principal)[:effective_limit]
    return {"traces": traces, "count": len(traces)}


@app.get("/observability/traces/{request_id}")
async def observability_trace(
    request_id: str,
    principal: AdminPrincipal = Depends(require_scope("observability:read")),
) -> dict[str, Any]:
    record = get_trace(request_id)
    if record is None:
        raise GatewayError("trace not found", code="not_found")
    allowed = _accessible_workspaces(principal)
    if allowed is not None and record.get("workspace") not in allowed:
        raise GatewayError("trace not found", code="not_found")
    return record


@app.get("/observability/sessions/{session_id}")
async def observability_session(
    session_id: str,
    limit: int = 200,
    principal: AdminPrincipal = Depends(require_scope("observability:read")),
) -> dict[str, Any]:
    allowed = _accessible_workspaces(principal)
    effective_limit = max(1, min(int(limit), 1000))
    traces = session_traces(session_id, limit=1000 if allowed is not None else effective_limit)
    traces = _filter_traces_for_principal(traces, principal)[:effective_limit]
    return {"session_id": session_id, "traces": traces, "count": len(traces)}


@app.post("/observability/trace-recording")
async def observability_trace_recording(
    payload: TraceRecordingToggle,
    _principal: AdminPrincipal = Depends(require_scope("observability:write")),
) -> dict[str, Any]:
    if not set_runtime_recording(payload.enabled):
        raise GatewayError(
            "trace recording is pinned by TRACE_ENABLED",
            code="setting_pinned",
        )
    record_audit_event(
        _principal.id,
        "observability.trace_recording",
        "trace-recording",
        details={"enabled": bool(payload.enabled)},
    )
    return observability_status()


@app.post("/observability/v1/traces")
async def ingest_otlp_traces(
    request: Request,
    _ingest: None = Depends(get_ingest_token),
) -> dict[str, Any]:
    """OTLP/HTTP JSON trace ingest. Write-only ingest token required."""
    raw = await read_body_limited(request, allowed_content_types=json_content_types())
    payload = parse_json_bytes(raw)
    result = await asyncio.to_thread(ingest_otlp_payload, payload)
    response: dict[str, Any] = {
        "partialSuccess": {},
        "accepted": result["accepted"],
        "rejected": result["rejected"],
    }
    if result["rejected"]:
        response["partialSuccess"] = {"rejectedSpans": str(result["rejected"])}
    return response


@app.get("/admin/v1/audit")
@app.get("/admin/v1/audit-log")
@app.get("/observability/audit")
@app.get("/observability/audit-log")
async def audit_log(
    limit: int = 100,
    actor: str | None = None,
    action: str | None = None,
    target: str | None = None,
    principal: AdminPrincipal = Depends(require_scope("audit:read")),
) -> dict[str, Any]:
    events = list_audit_events(
        limit=limit,
        actor=actor,
        action=action,
        target=target,
        workspace_ids=_accessible_workspaces(principal),
    )
    return {"events": events, "count": len(events)}


def _require_org_scope(principal: AdminPrincipal) -> None:
    if _accessible_workspaces(principal) is not None:
        raise PermissionDeniedError("organisation owner or admin role required")


@app.get("/admin/v1/provider-credentials")
async def list_provider_credentials(
    _principal: AdminPrincipal = Depends(require_scope("credentials:read")),
) -> dict[str, Any]:
    _require_org_scope(_principal)
    service = _credential_service()
    try:
        credentials = [item.to_dict() for item in service.list_credentials()]
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"credentials": credentials, "providers": service.provider_specs()}


@app.get("/admin/v1/provider-credentials/{name}")
async def get_provider_credential(
    name: str,
    _principal: AdminPrincipal = Depends(require_scope("credentials:read")),
) -> dict[str, Any]:
    _require_org_scope(_principal)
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
    _principal: AdminPrincipal = Depends(require_scope("credentials:write")),
) -> JSONResponse:
    _require_org_scope(_principal)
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
    record_audit_event(
        _principal.id,
        "credential.create",
        body.name,
        details={"provider": body.provider, "kind": body.kind or "key"},
    )
    return JSONResponse(status_code=201, content={"credential": summary.to_dict()})


@app.put("/admin/v1/provider-credentials/{name}")
async def put_provider_credential(
    name: str,
    body: CredentialUpsertRequest,
    _principal: AdminPrincipal = Depends(require_scope("credentials:write")),
) -> dict[str, Any]:
    _require_org_scope(_principal)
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
    record_audit_event(
        _principal.id,
        "credential.update",
        name,
        details={"provider": body.provider, "kind": body.kind or "key"},
    )
    return {"credential": summary.to_dict()}


@app.post("/admin/v1/provider-credentials/reseal")
async def reseal_provider_credentials(
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("credentials:write")),
) -> dict[str, Any]:
    """Re-encrypt stored provider credential envelopes to the current AEAD format/KEK."""
    raw = await request.body()
    body: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidRequestError("request body must be a JSON object") from exc
        if not isinstance(parsed, dict):
            raise InvalidRequestError("request body must be a JSON object")
        body = parsed
    service = _credential_service()
    try:
        result: dict[str, Any] = service.reseal_credentials(force=bool(body.get("force", False)))
    except Exception as exc:
        raise _management_error(exc) from exc
    record_audit_event(
        _principal.id,
        "credential.reseal",
        "provider-credentials",
        details={
            "resealed": result["resealed"],
            "total": result["total"],
            "remaining_legacy": result["remaining_legacy"],
            "force": bool(body.get("force", False)),
        },
    )
    return result


@app.delete("/admin/v1/provider-credentials/{name}")
async def delete_provider_credential(
    name: str,
    _principal: AdminPrincipal = Depends(require_scope("credentials:write")),
) -> dict[str, Any]:
    _require_org_scope(_principal)
    service = _credential_service()
    try:
        deleted = service.delete_credential(name)
        summary = service.get_credential(name)
    except Exception as exc:
        raise _management_error(exc) from exc
    record_audit_event(
        _principal.id,
        "credential.delete",
        name,
        details={"deleted": bool(deleted)},
    )
    return {
        "name": name,
        "deleted": deleted,
        "source": summary.source if summary is not None else "unset",
    }


@app.get("/admin/v1/provider-key-pools")
async def list_provider_key_pools(
    workspace_id: str | None = None,
    _principal: AdminPrincipal = Depends(require_scope("credentials:read")),
) -> dict[str, Any]:
    service = _credential_service()
    try:
        pools = service.key_pool_snapshots(workspace_id=workspace_id)
    except Exception as exc:
        raise _management_error(exc) from exc
    return {"pools": pools}


@app.get("/admin/v1/provider-health")
async def list_provider_health(
    _principal: AdminPrincipal = Depends(require_scope("credentials:read")),
) -> dict[str, Any]:
    from opengateway.health import get_health_tracker

    return {"providers": get_health_tracker().snapshot()}


@app.get("/admin/v1/workload-identities")
async def list_workload_identities(
    _principal: AdminPrincipal = Depends(require_scope("credentials:read")),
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


# ── Budgets and spend (ADR-008 / #135, integrated with control-plane RBAC) ──


def _principal_workspace_id(principal: AdminPrincipal, requested: str | None = None) -> str | None:
    scoped = getattr(principal, "workspace_id", None)
    if scoped:
        if requested and requested != scoped:
            raise PermissionDeniedError("admin credential is scoped to another workspace")
        return str(scoped)
    return requested


def _accessible_workspaces(principal: AdminPrincipal) -> set[str] | None:
    """None means org-wide access; otherwise the workspace ids the actor reaches."""
    if principal.kind in {"root", "legacy_admin"}:
        return None
    if getattr(principal, "workspace_id", None):
        return {str(principal.workspace_id)}
    if not principal.session or not principal.user_id:
        return None
    if principal.org_roles & {"owner", "admin"}:
        return None
    try:
        from opengateway.control_plane.service import get_control_plane_service

        _scopes, _org_roles, workspace_scopes = (
            get_control_plane_service().authorization_active_roles(principal)
        )
        return set(workspace_scopes)
    except Exception:
        return set()


def _budget_workspace_ids(budget: Any) -> set[str]:
    ids: set[str] = set()
    if getattr(budget, "workspace_id", None) not in (None, "*"):
        ids.add(str(budget.workspace_id))
    if getattr(budget, "scope", None) == "workspace":
        ids.add(str(budget.target))
    if getattr(budget, "scope", None) == "key" and getattr(budget, "target", None):
        try:
            from opengateway.control_plane.service import get_control_plane_service

            key = get_control_plane_service().get_key(str(budget.target))
            if key.get("workspace_id"):
                ids.add(str(key["workspace_id"]))
        except Exception:
            pass
    return ids


def _can_access_workspace_set(allowed: set[str] | None, workspace_ids: set[str]) -> bool:
    if allowed is None:
        return True
    if not workspace_ids:
        return False
    return bool(workspace_ids & allowed)


@app.get("/admin/v1/budgets")
async def admin_list_budgets(
    workspace_id: str | None = None,
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    workspace_id = _principal_workspace_id(principal, workspace_id)
    allowed = {workspace_id} if workspace_id else _accessible_workspaces(principal)
    budgets = [
        budget.to_admin_dict()
        for budget in list_budgets()
        if _can_access_workspace_set(allowed, _budget_workspace_ids(budget))
    ]
    return {"budgets": budgets, "count": len(budgets)}


@app.get("/admin/v1/budgets/{budget_id}")
async def admin_get_budget(
    budget_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    budget = get_budget(budget_id)
    if budget is None:
        raise GatewayError("budget not found", code="not_found")
    allowed = _accessible_workspaces(principal)
    if not _can_access_workspace_set(allowed, _budget_workspace_ids(budget)):
        raise PermissionDeniedError("budget is outside this principal's workspace scope")
    return {"budget": budget.to_admin_dict()}


@app.post("/admin/v1/budgets")
async def admin_create_budget(
    body: BudgetCreateRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> JSONResponse:
    scoped_ws = getattr(principal, "workspace_id", None)
    workspace_id = body.workspace_id
    target = body.target if body.target is not None else body.scope_id
    if scoped_ws:
        if workspace_id and workspace_id != scoped_ws:
            raise PermissionDeniedError("admin credential is scoped to another workspace")
        workspace_id = str(scoped_ws)
        if body.scope in {"organisation", "organization", "org"}:
            raise PermissionDeniedError(
                "workspace-scoped credential cannot manage organisation budgets"
            )
        if body.scope == "workspace":
            target = str(scoped_ws)
    budget = create_budget(
        scope=body.scope,
        target=target,
        limit_usd=body.limit_usd,
        window=body.window,
        on_limit=body.mode or body.on_limit,
        unknown_price=body.unknown_price,
        thresholds=body.thresholds,
        workspace_id=workspace_id,
        org_id=body.org_id,
        budget_id=body.id,
        metadata=body.metadata,
    )
    record_audit_event(
        principal.id,
        "budget.create",
        budget.id,
        details={
            "scope": budget.scope,
            "target": budget.target,
            "window": budget.window,
            "limit_usd": budget.limit_usd,
            "mode": budget.on_limit,
        },
        workspace_id=(budget.target if budget.scope == "workspace" else budget.workspace_id)
        if budget.workspace_id not in (None, "*") or budget.scope == "workspace"
        else None,
    )
    return JSONResponse(status_code=201, content={"budget": budget.to_admin_dict()})


@app.patch("/admin/v1/budgets/{budget_id}")
async def admin_update_budget(
    budget_id: str,
    body: BudgetUpdateRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    existing = get_budget(budget_id)
    if existing is None:
        raise GatewayError("budget not found", code="not_found")
    if not _can_access_workspace_set(
        _accessible_workspaces(principal), _budget_workspace_ids(existing)
    ):
        raise PermissionDeniedError("budget is outside this principal's workspace scope")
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
    record_audit_event(
        principal.id,
        "budget.update",
        budget.id,
        details={
            "limit_usd": budget.limit_usd,
            "mode": budget.on_limit,
            "window": budget.window,
        },
        workspace_id=(budget.target if budget.scope == "workspace" else budget.workspace_id)
        if budget.workspace_id not in (None, "*") or budget.scope == "workspace"
        else None,
    )
    return {"budget": budget.to_admin_dict()}


@app.delete("/admin/v1/budgets/{budget_id}")
async def admin_delete_budget(
    budget_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    existing = get_budget(budget_id)
    if existing is None:
        raise GatewayError("budget not found", code="not_found")
    if not _can_access_workspace_set(
        _accessible_workspaces(principal), _budget_workspace_ids(existing)
    ):
        raise PermissionDeniedError("budget is outside this principal's workspace scope")
    deleted = delete_budget(budget_id)
    if not deleted:
        raise GatewayError("budget not found", code="not_found")
    record_audit_event(
        principal.id,
        "budget.delete",
        budget_id,
        details={},
        workspace_id=(existing.target if existing.scope == "workspace" else existing.workspace_id)
        if existing.workspace_id not in (None, "*") or existing.scope == "workspace"
        else None,
    )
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
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, Any]:
    workspace_id = _principal_workspace_id(principal, workspace_id)
    report = spend_report(
        key_id=key_id,
        person_id=person_id,
        model=model,
        workspace_id=workspace_id,
        org_id=org_id,
        since=since,
        until=until,
        limit=limit,
    )
    allowed = _accessible_workspaces(principal)
    if allowed is not None and not workspace_id:
        report["records"] = [row for row in report["records"] if row.get("workspace_id") in allowed]
        report["count"] = len(report["records"])
        report["total_cost_usd"] = round(
            sum(float(row.get("cost_usd") or 0.0) for row in report["records"]), 10
        )
        report["total_tokens"] = sum(int(row.get("total_tokens") or 0) for row in report["records"])
    return report


@app.post("/admin/v1/spend/reprice")
async def admin_reprice_spend(
    body: RepriceRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    updated = reprice_unknown_spend(body.model, body.input_price_per_1k, body.output_price_per_1k)
    record_audit_event(
        principal.id,
        "spend.reprice",
        body.model,
        details={"updated": updated},
    )
    return {"model": body.model, "updated": updated}


# ── Alerts inbox, channels and delivery (ADR-008 / #136) ────────────────────


def _alert_listing_actor(
    actor: Actor,
    *,
    unread_only: bool,
    limit: int,
) -> dict[str, Any]:
    alerts = list_visible_alerts(actor, only_unread=unread_only, limit=limit)
    return {"alerts": alerts, "count": len(alerts), "unread_count": unread_count(actor)}


def _alert_listing(
    virtual_key: VirtualKey,
    *,
    unread_only: bool,
    limit: int,
) -> dict[str, Any]:
    actor = Actor.from_auth(virtual_key)
    return _alert_listing_actor(actor, unread_only=unread_only, limit=limit)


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
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, Any]:
    return _alert_listing_actor(
        Actor.from_principal(principal),
        unread_only=bool(unread_only or unread),
        limit=limit,
    )


@app.get("/admin/v1/alerts/unread-count")
async def admin_unread_count_endpoint(
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, int]:
    return {"unread_count": unread_count(Actor.from_principal(principal))}


@app.post("/admin/v1/alerts/{alert_id}/read")
async def admin_mark_alert_read_endpoint(
    alert_id: str,
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, Any]:
    alert = mark_alert_read(alert_id, Actor.from_principal(principal))
    return {"alert": alert}


@app.post("/admin/v1/alerts/read-all")
async def admin_mark_all_alerts_read_endpoint(
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, Any]:
    marked = mark_all_alerts_read(Actor.from_principal(principal))
    return {"marked": marked}


@app.post("/admin/v1/alerts/evaluate")
async def admin_evaluate_alerts(
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    if _accessible_workspaces(principal) is not None:
        raise PermissionDeniedError("evaluating all alerts requires organisation scope")
    created = evaluate_alerts()
    processed = process_due_deliveries()
    record_audit_event(
        principal.id,
        "alert.evaluate",
        "alerts",
        details={"created": len(created), "processed": len(processed)},
    )
    return {"created": created, "created_count": len(created), "processed": len(processed)}


def _check_channel_scope(principal: AdminPrincipal, channel_id: str | None) -> None:
    if not channel_id:
        return
    from opengateway.budgets import get_store as governance_store

    raw = governance_store().get_channel(channel_id)
    if raw is None:
        return
    allowed = _accessible_workspaces(principal)
    if allowed is None:
        return
    channel_ws = raw.get("workspace_id")
    if not channel_ws or channel_ws not in allowed:
        raise PermissionDeniedError("alert channel is outside this principal's workspace scope")


@app.get("/admin/v1/alert-channels")
async def admin_list_alert_channels(
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    from opengateway.budgets import get_store as governance_store

    allowed = _accessible_workspaces(principal)
    channels = []
    for raw in governance_store().list_channels():
        if allowed is not None and raw.get("workspace_id") not in allowed:
            continue
        from opengateway.alerts import channel_summary

        channels.append(channel_summary(raw))
    return {"channels": channels, "count": len(channels)}


@app.get("/admin/v1/alert-channels/{channel_id}")
async def admin_get_alert_channel(
    channel_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    _check_channel_scope(principal, channel_id)
    summary = get_channel_summary(channel_id)
    if summary is None:
        raise GatewayError("alert channel not found", code="not_found")
    return {"channel": summary}


@app.post("/admin/v1/alert-channels")
async def admin_create_alert_channel(
    body: AlertChannelCreateRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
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
    scoped_ws = getattr(principal, "workspace_id", None)
    allowed = _accessible_workspaces(principal)
    workspace_id = body.workspace_id
    if scoped_ws:
        if workspace_id and workspace_id != scoped_ws:
            raise PermissionDeniedError("admin credential is scoped to another workspace")
        workspace_id = str(scoped_ws)
    elif allowed is not None:
        if workspace_id is None or workspace_id not in allowed:
            raise PermissionDeniedError("alert channel is outside this principal's workspace scope")
    summary = create_channel(
        name=body.name,
        kind=body.kind,
        config=config,
        recipient_role=body.recipient_role,
        workspace_id=workspace_id,
        org_id=body.org_id,
        channel_id=body.id,
    )
    record_audit_event(
        principal.id,
        "alert_channel.create",
        str(summary["id"]),
        details={"kind": summary["kind"], "name": summary["name"]},
        workspace_id=summary.get("workspace_id"),
    )
    return JSONResponse(status_code=201, content={"channel": summary})


@app.patch("/admin/v1/alert-channels/{channel_id}")
async def admin_update_alert_channel(
    channel_id: str,
    body: AlertChannelUpdateRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    _check_channel_scope(principal, channel_id)
    summary = update_channel(
        channel_id,
        name=body.name,
        config=body.config,
        recipient_role=body.recipient_role,
        workspace_id=body.workspace_id,
        org_id=body.org_id,
    )
    record_audit_event(
        principal.id,
        "alert_channel.update",
        channel_id,
        details={"name": summary["name"]},
        workspace_id=summary.get("workspace_id"),
    )
    return {"channel": summary}


@app.delete("/admin/v1/alert-channels/{channel_id}")
async def admin_delete_alert_channel(
    channel_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    _check_channel_scope(principal, channel_id)
    deleted = delete_channel(channel_id)
    if not deleted:
        raise GatewayError("alert channel not found", code="not_found")
    record_audit_event(
        principal.id,
        "alert_channel.delete",
        channel_id,
        details={},
        workspace_id=(getattr(principal, "workspace_id", None)),
    )
    return {"id": channel_id, "deleted": True}


@app.post("/admin/v1/alert-channels/{channel_id}/test")
async def admin_test_alert_channel(
    channel_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    _check_channel_scope(principal, channel_id)
    result = test_send(principal.id, channel_id=channel_id)
    record_audit_event(
        principal.id,
        "alert_channel.test",
        channel_id,
        details={"kind": result.get("kind")},
    )
    return result


@app.post("/admin/v1/alert-channels/test-send")
@app.post("/admin/v1/alerts/test-send")
async def admin_test_send(
    body: AlertTestSendRequest,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    channel_id = body.channel_id
    if (
        channel_id is None
        and body.channel
        and (body.kind is None or body.channel.startswith(("ch_", "env:")))
    ):
        channel_id = body.channel
    if channel_id:
        _check_channel_scope(principal, channel_id)
    if (body.webhook_url or body.url) and _accessible_workspaces(principal) is not None:
        raise PermissionDeniedError(
            "arbitrary webhook test sends require org-level scope; use a stored channel instead"
        )
    result = test_send(
        principal.id,
        kind=body.kind,
        to=body.to or body.email or body.recipient,
        webhook_url=body.webhook_url or body.url,
        channel_id=channel_id,
    )
    record_audit_event(
        principal.id,
        "alert.test_send",
        str(channel_id or body.kind or "alert"),
        details={"kind": result.get("kind")},
    )
    return result


@app.get("/admin/v1/alert-deliveries")
async def admin_list_deliveries(
    alert_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    principal: AdminPrincipal = Depends(require_scope("usage:read")),
) -> dict[str, Any]:
    allowed = _accessible_workspaces(principal)
    deliveries = list_deliveries(alert_id=alert_id, status=status, limit=limit)
    if allowed is not None:
        from opengateway.budgets import get_store as governance_store

        store = governance_store()
        filtered = []
        for delivery in deliveries:
            alert_id = delivery.get("alert_id")
            alert = store.get_alert(str(alert_id)) if alert_id else None
            if alert is None:
                continue
            if alert.get("workspace_id") in allowed:
                filtered.append(delivery)
        deliveries = filtered
    return {"deliveries": deliveries, "count": len(deliveries)}


@app.post("/admin/v1/alert-deliveries/process")
async def admin_process_deliveries(
    force: bool = False,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    if _accessible_workspaces(principal) is not None:
        raise PermissionDeniedError("processing all alert deliveries requires organisation scope")
    processed = process_due_deliveries(force=force)
    record_audit_event(
        principal.id,
        "alert_delivery.process",
        "deliveries",
        details={"processed": len(processed), "force": bool(force)},
    )
    return {"processed": processed, "count": len(processed)}


@app.post("/admin/v1/alert-deliveries/{delivery_id}/retry")
async def admin_retry_delivery(
    delivery_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    from opengateway.budgets import get_store as governance_store

    allowed = _accessible_workspaces(principal)
    if allowed is not None:
        store = governance_store()
        existing = store.get_delivery(delivery_id)
        if existing is None:
            raise GatewayError("delivery not found", code="not_found")
        alert = store.get_alert(str(existing.get("alert_id") or ""))
        if alert is None or alert.get("workspace_id") not in allowed:
            raise GatewayError("delivery not found", code="not_found")
        channel_id = existing.get("channel_id")
        if channel_id:
            channel = store.get_channel(str(channel_id))
            if channel is None or channel.get("workspace_id") not in allowed:
                raise GatewayError("delivery not found", code="not_found")
    delivery = attempt_delivery(delivery_id)
    alert_id = delivery.get("alert_id")
    alert = governance_store().get_alert(str(alert_id)) if alert_id else None
    record_audit_event(
        principal.id,
        "alert_delivery.retry",
        delivery_id,
        details={"status": delivery.get("status")},
        workspace_id=(alert or {}).get("workspace_id"),
    )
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


async def _read_optional_json_object(request: Request) -> dict[str, Any]:
    raw = await read_body_limited(request, allowed_content_types=json_content_types())
    if not raw:
        return {}
    payload = parse_json_bytes(raw)
    assert isinstance(payload, dict)
    return payload


@app.get("/admin/v1/strategies")
async def list_routing_strategies(
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.routers import list_strategies

    return {"strategies": list_strategies()}


@app.post("/admin/v1/strategies")
async def create_routing_strategy(
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> JSONResponse:
    from opengateway.routers import create_strategy

    payload = await _read_json_object(request)
    strategy = create_strategy(payload)
    return JSONResponse(status_code=201, content={"strategy": strategy})


@app.get("/admin/v1/strategies/{strategy_id}")
async def get_routing_strategy(
    strategy_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.routers import get_strategy

    return {"strategy": get_strategy(strategy_id)}


@app.put("/admin/v1/strategies/{strategy_id}")
async def update_routing_strategy(
    strategy_id: str,
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> dict[str, Any]:
    from opengateway.routers import update_strategy

    payload = await _read_json_object(request)
    return {"strategy": update_strategy(strategy_id, payload)}


@app.delete("/admin/v1/strategies/{strategy_id}")
async def delete_routing_strategy(
    strategy_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> dict[str, Any]:
    from opengateway.routers import delete_strategy

    return delete_strategy(strategy_id)


@app.get("/admin/v1/routers")
async def list_routing_routers(
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.routers import list_routers

    return {"routers": list_routers()}


@app.post("/admin/v1/routers")
async def create_routing_router(
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> JSONResponse:
    from opengateway.routers import create_router

    payload = await _read_json_object(request)
    router = create_router(payload)
    return JSONResponse(status_code=201, content={"router": router})


@app.post("/admin/v1/routers/{router_id:path}/explain")
async def explain_routing_router_admin(
    router_id: str,
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    return await _explain_router_request(router_id, request)


@app.get("/admin/v1/routers/{router_id:path}/explain")
async def explain_routing_router_admin_get(
    router_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.routers import explain_router

    return explain_router(router_id)


@app.post("/v1/routers/{router_id:path}/explain")
async def explain_routing_router(
    router_id: str,
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> dict[str, Any]:
    return await _explain_router_request(
        router_id,
        request,
        key_models=virtual_key.models,
    )


async def _explain_router_request(
    router_id: str,
    request: Request,
    *,
    key_models: list[str] | None = None,
) -> dict[str, Any]:
    from opengateway.routers import explain_router

    payload = await _read_optional_json_object(request)
    raw_request = payload.get("request")
    request_body = raw_request if isinstance(raw_request, dict) else payload or None
    allow = payload.get("provider_allow")
    order = payload.get("provider_order")
    provider_allow = tuple(str(item) for item in allow) if isinstance(allow, list) else None
    provider_order = tuple(str(item) for item in order) if isinstance(order, list) else None
    dialect = payload.get("dialect")
    return explain_router(
        router_id,
        dialect=dialect if isinstance(dialect, str) and dialect else "openai",
        request_body=request_body,
        provider_allow=provider_allow,
        provider_order=provider_order,
        key_models=key_models,
    )


@app.get("/admin/v1/routers/{router_id:path}")
async def get_routing_router(
    router_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.routers import get_router

    return {"router": get_router(router_id)}


@app.put("/admin/v1/routers/{router_id:path}")
async def update_routing_router(
    router_id: str,
    request: Request,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> dict[str, Any]:
    from opengateway.routers import update_router

    payload = await _read_json_object(request)
    return {"router": update_router(router_id, payload)}


@app.delete("/admin/v1/routers/{router_id:path}")
async def delete_routing_router(
    router_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:write")),
) -> dict[str, Any]:
    from opengateway.routers import delete_router

    return delete_router(router_id)


def _upstream_error() -> GatewayError:
    return GatewayError("upstream provider error", code="upstream_error")


def cli() -> None:
    """CLI entry point for `opengateway` command."""
    import uvicorn

    settings = get_settings()
    configure_logging(settings.log_level)
    uvicorn.run(
        "opengateway.main:app",
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
        reload=settings.debug,
        log_level=uvicorn_log_level(settings.log_level),
    )
