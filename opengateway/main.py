from __future__ import annotations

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
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    _anext_or_none,
    chat_stream_with_fallback,
    chat_with_fallback,
    resolve_route,
)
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

        async def stream_generator() -> AsyncGenerator[str, None]:
            try:
                if first_chunk is not None:
                    yield format_data_event(first_chunk)
                    async for chunk in stream:
                        yield format_data_event(chunk)
            except StreamFallbackError as exc:
                logger.warning(
                    "upstream_stream_failed_mid_stream",
                    model=body.model,
                    primary=primary_module,
                    fallback=fallback_module,
                    on_fallback=exc.on_fallback,
                    error=str(exc.original),
                )
            finally:
                cancel.set()
                await stream.aclose()
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            stream_generator(),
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
