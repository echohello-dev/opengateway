from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncGenerator, Callable
from typing import Any

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from opengateway.auth import AuthService, VirtualKey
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
    ProviderNotConfiguredError,
    code_for_status,
    openai_error_body,
    retry_headers,
    to_gateway_error,
    upstream_stream_error_frame,
)
from opengateway.metrics import HttpMetricsMiddleware, observe_tokens, render_metrics
from opengateway.mojo_bridge.chat import (
    _enforce_cost_cap,
    _enforce_rate_limit,
    _validate_request,
)
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.models import handle_get_model, handle_list_models
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    chat_stream_with_fallback,
    chat_with_fallback,
    resolve_route,
)
from opengateway.mojo_bridge.stream import _extract_total_tokens
from opengateway.request_id import RequestIdMiddleware
from opengateway.sse import format_data_event

logger = structlog.get_logger()


class ChatCompletionRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]]
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    stream: bool = False

    model_config = ConfigDict(extra="allow")


# --- Dependencies ---


def get_auth_service() -> AuthService:
    settings = get_settings()
    return AuthService(root_key=settings.root_key)


async def get_virtual_key(
    request: Request,
    auth: AuthService = Depends(get_auth_service),
) -> VirtualKey:
    return await auth.authenticate(request)


async def _relay_chat_stream(
    stream: AsyncGenerator[str, None],
    first_chunk: str | None,
    *,
    key_id: str,
    model: str,
    cancel: threading.Event,
    on_mid_stream_error: Callable[[StreamFallbackError], None],
) -> AsyncGenerator[str, None]:
    """Forward upstream chunks as SSE and record usage when the stream finishes.

    A client disconnect (``GeneratorExit`` or task cancellation) skips
    the usage write, matching the Mojo bridge pump.
    """
    total_tokens = 0
    client_gone = False

    def note(chunk: str | None) -> None:
        nonlocal total_tokens
        if not chunk:
            return
        found = _extract_total_tokens(chunk)
        if found:
            total_tokens = found

    try:
        try:
            if first_chunk is not None:
                note(first_chunk)
                yield format_data_event(first_chunk)
                async for chunk in stream:
                    note(chunk)
                    yield format_data_event(chunk)
        except StreamFallbackError as exc:
            on_mid_stream_error(exc)
            # Headers are already sent: report the failure in-stream, in
            # the Chat Completions shape, after any text already relayed.
            yield upstream_stream_error_frame()
            return
        except (GeneratorExit, asyncio.CancelledError):
            client_gone = True
            raise
        yield "data: [DONE]\n\n"
    finally:
        if not client_gone:
            record_usage_for(key_id, total_tokens)
            observe_tokens(model, total_tokens)
        cancel.set()
        await stream.aclose()


# --- App ---

app = FastAPI(
    title="OpenGateway",
    version="0.1.0",
    description="Open-source AI gateway. All features free.",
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


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
) -> Response:
    payload = await _read_json_object(request)
    _validate_request(payload)
    try:
        body = ChatCompletionRequest.model_validate(payload)
    except ValidationError as exc:
        raise InvalidRequestError("invalid request body") from exc

    allow, preference = parse_provider_controls(
        request.headers.get("x-og-provider"),
        request.headers.get("x-og-provider-order"),
    )
    enforce_workspace_active()
    resolved: Any = None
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

    # Same estimate and per-key RPM check as the Mojo bridge, and before
    # provider resolution, so a capped (402) or rate-limited (429) key is
    # refused rather than 503 when the upstream key is unset.
    route, _resolved_module = resolve_route(body.model)
    _enforce_cost_cap(virtual_key.max_cost_usd, route, body.model_dump())
    _enforce_rate_limit(virtual_key.key_id, virtual_key.rpm_limit)

    targets = resolved.targets
    primary_module = targets[0].module
    fallback_module = targets[1].module if len(targets) > 1 else None
    trust_headers: dict[str, str] = {}
    if resolved.entry is not None and resolved.entry.trust == "unreviewed":
        trust_headers["x-og-model-trust"] = "unreviewed"
    request_body = body.model_dump()

    if body.stream:
        cancel = threading.Event()
        stream = chat_stream_with_fallback(
            request_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            cancel=cancel,
            providers=targets,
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

        return StreamingResponse(
            _relay_chat_stream(
                stream,
                first_chunk,
                key_id=virtual_key.key_id,
                model=body.model,
                cancel=cancel,
                on_mid_stream_error=_log_mid_stream,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                **trust_headers,
            },
        )

    try:
        envelope, used_module = await chat_with_fallback(
            request_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            providers=targets,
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
    observe_tokens(body.model, total_tokens)
    return JSONResponse(content=envelope, headers=trust_headers)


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
