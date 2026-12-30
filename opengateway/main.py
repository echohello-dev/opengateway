from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from opengateway.auth import AuthService, VirtualKey
from opengateway.config import RouteRule, get_settings
from opengateway.errors import (
    UPSTREAM_MESSAGE,
    ProviderAdapterMissingError,
    error_envelope,
    error_type_for_status,
    upstream_envelope,
    upstream_error_code,
)
from opengateway.log_setup import configure_logging, uvicorn_log_level
from opengateway.metrics import HttpMetricsMiddleware, observe_tokens, render_metrics
from opengateway.mojo_bridge.chat import (
    _enforce_cost_cap,
    _enforce_rate_limit,
    _enforce_tpm,
    _validate_request,
)
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    chat_stream_with_fallback,
    chat_with_fallback,
    resolve_route,
)
from opengateway.mojo_bridge.stream import _extract_usage
from opengateway.request_id import RequestIdMiddleware
from opengateway.request_log import log_chat_outcome
from opengateway.router import ProviderNotConfiguredError, Router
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


class _UpstreamHTTPException(HTTPException):
    """A 502 that carries the upstream ``error.code``."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__(status_code=502, detail=UPSTREAM_MESSAGE)
        self.code = upstream_error_code(
            exc.original if isinstance(exc, StreamFallbackError) else exc
        )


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


async def _relay_chat_stream(
    stream: AsyncGenerator[str, None],
    first_chunk: str | None,
    *,
    key_id: str,
    model: str,
    cancel: threading.Event,
    on_mid_stream_error: Callable[[StreamFallbackError], None],
    started: float,
    route: RouteRule | None,
) -> AsyncGenerator[str, None]:
    """Forward upstream chunks as SSE and record usage when the stream finishes.

    A client disconnect (``GeneratorExit`` or task cancellation) skips
    the usage write, matching the Mojo bridge pump. The JSON chat log
    still records whatever usage the stream had already carried.
    """
    usage: dict[str, int] | None = None
    client_gone = False

    def note(chunk: str | None) -> None:
        nonlocal usage
        if not chunk:
            return
        found = _extract_usage(chunk)
        if found is not None:
            usage = found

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
            envelope = upstream_envelope(upstream_error_code(exc.original))
            yield format_data_event(json.dumps(envelope))
        except (GeneratorExit, asyncio.CancelledError):
            client_gone = True
            raise
        yield "data: [DONE]\n\n"
    finally:
        total_tokens = usage["total_tokens"] if usage else 0
        if not client_gone:
            record_usage_for(key_id, total_tokens)
            observe_tokens(model, total_tokens)
        log_chat_outcome(
            key_id=key_id,
            model=model,
            status=200,
            started=started,
            stream=True,
            usage=usage,
            route=route,
        )
        cancel.set()
        await stream.aclose()


# --- App ---


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Apply ``LOG_LEVEL`` before the first request, including under uvicorn."""
    configure_logging()
    yield


app = FastAPI(
    title="OpenGateway",
    version="0.1.0",
    description="Open-source AI gateway. All features free.",
    lifespan=_lifespan,
)
app.add_middleware(HttpMetricsMiddleware)
# Outermost, so health, metrics, errors, and streams all carry the id.
app.add_middleware(RequestIdMiddleware)


def _error_message(detail: object) -> str:
    if isinstance(detail, str) and detail:
        return detail
    return "invalid request"


@app.exception_handler(HTTPException)
async def openai_error_envelope(_request: Request, exc: HTTPException) -> JSONResponse:
    """Match the Mojo bridge: ``{"error": {"message", "type", "code"?}}``."""
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(
            error_type_for_status(exc.status_code),
            _error_message(exc.detail),
            getattr(exc, "code", None),
        ),
        headers=exc.headers,
    )


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Read a JSON object. Auth has already run, matching the bridge order."""
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="missing or empty field: model")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        # ValueError covers bad JSON and bad UTF-8. Deep nesting raises RecursionError.
        raise HTTPException(status_code=400, detail="request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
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
        return Response(status_code=404)
    payload, content_type = render_metrics()
    return Response(content=payload, headers={"Content-Type": content_type})


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
    router: Router = Depends(get_router),
) -> Response:
    started = time.perf_counter()
    route_box = _RouteBox()
    try:
        return await _complete_chat(
            request,
            virtual_key,
            router,
            started=started,
            route_box=route_box,
        )
    except HTTPException as exc:
        # Auth failures never reach here: the dependency logs those
        # before the body is read. ``route_box`` holds whatever this
        # attempt resolved before the rejection.
        log_chat_outcome(
            key_id=virtual_key.key_id,
            model=route_box.model,
            status=exc.status_code,
            started=started,
            stream=bool(getattr(request.state, "chat_stream", False)),
            usage=None,
            route=route_box.route,
        )
        raise


class _RouteBox:
    """Mutable slot so a raised ``HTTPException`` can still name the model."""

    def __init__(self) -> None:
        self.model = ""
        self.route: RouteRule | None = None


async def _complete_chat(
    request: Request,
    virtual_key: VirtualKey,
    router: Router,
    *,
    started: float,
    route_box: _RouteBox,
) -> Response:
    payload = await _read_json_object(request)
    raw_model = payload.get("model")
    if isinstance(raw_model, str):
        route_box.model = raw_model
    request.state.chat_stream = payload.get("stream") is True
    try:
        _validate_request(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        body = ChatCompletionRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail="invalid request body") from exc

    route_box.model = body.model
    request.state.chat_stream = body.stream

    if not virtual_key.has_model_access(body.model):
        raise HTTPException(
            status_code=403,
            detail=f"model not allowed for this key: {body.model}",
        )

    if not virtual_key.is_within_budget():
        raise HTTPException(status_code=429, detail="budget exceeded")

    # Same estimate and per-key RPM / TPM checks as the Mojo bridge, and
    # before provider resolution, so a capped or rate-limited key is 429
    # rather than 503 when the upstream key is unset.
    route, _resolved_module = resolve_route(body.model)
    route_box.route = route
    request_body = body.model_dump()
    try:
        _enforce_cost_cap(virtual_key.max_cost_usd, route, request_body)
        _enforce_rate_limit(virtual_key.key_id, virtual_key.rpm_limit)
        _enforce_tpm(virtual_key.key_id, virtual_key.tpm_limit, route, request_body)
    except PermissionError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    try:
        modules = router.resolve_modules(body.model)
    except ProviderNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if modules is None:
        raise HTTPException(status_code=400, detail=f"Unknown model: {body.model}")

    primary_module, fallback_module = modules

    if body.stream:
        cancel = threading.Event()
        stream = chat_stream_with_fallback(
            request_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            cancel=cancel,
        )
        try:
            first_chunk = await _anext_or_none(stream)
        except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
            await stream.aclose()
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (StreamFallbackError, RuntimeError) as exc:
            await stream.aclose()
            logger.warning(
                "upstream_stream_failed_before_first_frame",
                model=body.model,
                primary=primary_module,
                fallback=fallback_module,
                error=str(exc),
            )
            raise _UpstreamHTTPException(exc) from exc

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
                started=started,
                route=route,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        envelope, used_module = await chat_with_fallback(
            request_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
        )
    except (ProviderAdapterMissingError, ProviderNotConfiguredError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.warning(
            "upstream_chat_failed",
            model=body.model,
            primary=primary_module,
            fallback=fallback_module,
            error=str(exc),
        )
        raise _UpstreamHTTPException(exc) from exc

    if used_module != primary_module:
        logger.info(
            "chat_served_by_fallback",
            model=body.model,
            primary=primary_module,
            fallback=used_module,
        )
    raw_usage = envelope.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else None
    total_tokens = int((usage or {}).get("total_tokens") or 0)
    record_usage_for(virtual_key.key_id, total_tokens)
    observe_tokens(body.model, total_tokens)
    log_chat_outcome(
        key_id=virtual_key.key_id,
        model=body.model,
        status=200,
        started=started,
        stream=False,
        usage=usage,
        route=route,
    )
    return JSONResponse(content=envelope)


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
