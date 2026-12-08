from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator
from typing import Any

import structlog
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict

from opengateway.auth import AuthService, VirtualKey
from opengateway.config import get_settings
from opengateway.mojo_bridge.chat import _enforce_cost_cap, _enforce_rate_limit
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    chat_stream_with_fallback,
    chat_with_fallback,
    resolve_route,
)
from opengateway.mojo_bridge.stream import _extract_total_tokens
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


async def iterate_completion_stream(
    stream: AsyncGenerator[str, None],
    first_chunk: str | None,
    cancel: threading.Event,
    *,
    key_id: str,
    model: str,
    primary_module: str,
    fallback_module: str | None,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames and record ``usage.total_tokens`` when the stream ends.

    A client disconnect (``GeneratorExit`` or ``CancelledError``) skips
    recording, matching the Mojo pump. A mid-stream provider error still
    ends with ``[DONE]`` and records whatever usage was already seen.
    """
    total_tokens = 0
    disconnected = False
    try:
        if first_chunk is not None:
            total_tokens = _extract_total_tokens(first_chunk) or total_tokens
            yield format_data_event(first_chunk)
            async for chunk in stream:
                total_tokens = _extract_total_tokens(chunk) or total_tokens
                yield format_data_event(chunk)
    except StreamFallbackError as exc:
        logger.warning(
            "upstream_stream_failed_mid_stream",
            model=model,
            primary=primary_module,
            fallback=fallback_module,
            on_fallback=exc.on_fallback,
            error=str(exc.original),
        )
    except (GeneratorExit, asyncio.CancelledError):
        disconnected = True
        raise
    finally:
        cancel.set()
        try:
            await stream.aclose()
        finally:
            if not disconnected:
                record_usage_for(key_id, total_tokens)
    yield "data: [DONE]\n\n"


# --- App ---

app = FastAPI(
    title="OpenGateway",
    version="0.1.0",
    description="Open-source AI gateway. All features free.",
)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    virtual_key: VirtualKey = Depends(get_virtual_key),
    router: Router = Depends(get_router),
) -> Response:
    if not virtual_key.has_model_access(body.model):
        raise HTTPException(status_code=403, detail="Model not allowed for this key")

    if not virtual_key.is_within_budget():
        raise HTTPException(status_code=429, detail="Budget exceeded")

    # Same estimate and per-key RPM check as the Mojo bridge, and before
    # provider resolution, so a capped or rate-limited key is 429 rather
    # than 503 when the upstream key is unset.
    route, _resolved_module = resolve_route(body.model)
    try:
        _enforce_cost_cap(virtual_key.max_cost_usd, route, body.model_dump())
        _enforce_rate_limit(virtual_key.key_id, virtual_key.rpm_limit)
    except PermissionError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    try:
        modules = router.resolve_modules(body.model)
    except ProviderNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if modules is None:
        raise HTTPException(status_code=400, detail=f"Unknown model: {body.model}")

    primary_module, fallback_module = modules
    request_body = body.model_dump()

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
        except (StreamFallbackError, RuntimeError) as exc:
            await stream.aclose()
            logger.warning(
                "upstream_stream_failed_before_first_frame",
                model=body.model,
                primary=primary_module,
                fallback=fallback_module,
                error=str(exc),
            )
            raise HTTPException(status_code=502, detail="Upstream provider error") from exc

        return StreamingResponse(
            iterate_completion_stream(
                stream,
                first_chunk,
                cancel,
                key_id=virtual_key.key_id,
                model=body.model,
                primary_module=primary_module,
                fallback_module=fallback_module,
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
    except RuntimeError as exc:
        logger.warning(
            "upstream_chat_failed",
            model=body.model,
            primary=primary_module,
            fallback=fallback_module,
            error=str(exc),
        )
        raise HTTPException(status_code=502, detail="Upstream provider error") from exc

    if used_module != primary_module:
        logger.info(
            "chat_served_by_fallback",
            model=body.model,
            primary=primary_module,
            fallback=used_module,
        )
    usage = envelope.get("usage") or {}
    record_usage_for(virtual_key.key_id, int(usage.get("total_tokens", 0)))
    return JSONResponse(content=envelope)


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
