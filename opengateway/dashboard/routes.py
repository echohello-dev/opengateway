"""Web dashboard: static assets, session invite acceptance and Mojo bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from opengateway import __version__
from opengateway.control_plane.errors import (
    ControlPlaneNotFoundError,
    ControlPlaneValidationError,
)
from opengateway.control_plane.service import get_control_plane_service
from opengateway.errors import (
    GatewayError,
    InvalidJsonError,
    InvalidRequestError,
    to_gateway_error,
)

router = APIRouter(tags=["dashboard"])

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".map": "application/json",
    ".woff2": "font/woff2",
}
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'"
    ),
}


def _asset_version() -> str:
    return str(__version__)


def _index_response() -> Response:
    html_path = _STATIC_DIR / "index.html"
    html = html_path.read_text(encoding="utf-8").replace("__ASSET_VERSION__", _asset_version())
    headers = {
        **_SECURITY_HEADERS,
        "Cache-Control": "no-cache",
    }
    return Response(content=html, media_type="text/html; charset=utf-8", headers=headers)


@router.get("/dashboard")
@router.get("/dashboard/")
async def dashboard_index() -> Response:
    return _index_response()


@router.get("/dashboard/assets/{asset_path:path}")
async def dashboard_asset(asset_path: str) -> Response:
    relative = Path(asset_path)
    if (
        not asset_path
        or relative.is_absolute()
        or ".." in relative.parts
        or any(part.startswith(".") for part in relative.parts)
    ):
        raise GatewayError("Not Found", code="not_found")
    media_type = _MEDIA_TYPES.get(relative.suffix.lower())
    if media_type is None:
        raise GatewayError("Not Found", code="not_found")
    target = (_STATIC_DIR / relative).resolve()
    if _STATIC_DIR.resolve() not in target.parents or not target.is_file():
        raise GatewayError("Not Found", code="not_found")
    payload = target.read_bytes()
    headers = {
        **_SECURITY_HEADERS,
        "Cache-Control": "public, max-age=31536000, immutable",
    }
    return Response(content=payload, media_type=media_type, headers=headers)


def _map_error(exc: Exception) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, ControlPlaneNotFoundError):
        return GatewayError(str(exc), code="not_found")
    if isinstance(exc, ControlPlaneValidationError):
        return InvalidRequestError(str(exc))
    raise exc


async def _read_object(request: Request) -> dict[str, Any]:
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


@router.post("/dashboard/api/invites/accept")
async def accept_invite_dashboard(request: Request) -> JSONResponse:
    """Accept an invite and sign the new account in with a dashboard session."""
    body = await _read_object(request)
    service = get_control_plane_service()
    try:
        accepted = service.accept_invite(token=body.get("token", ""), name=body.get("name"))
        ttl_hours = body.get("ttl_hours", 12)
        if not isinstance(ttl_hours, int) or isinstance(ttl_hours, bool):
            raise InvalidRequestError("ttl_hours must be an integer")
        session = service.create_invite_session(
            user_id=str(accepted["user"]["id"]),
            invite_id=str(accepted.get("invite_id") or ""),
            ttl_hours=ttl_hours,
        )
    except Exception as exc:
        raise _map_error(exc) from exc
    return JSONResponse(
        status_code=200,
        content={
            "user": accepted["user"],
            "role_assignments": accepted["role_assignments"],
            "session": {key: value for key, value in session.items() if key != "user"},
            "session_token": session["session_token"],
        },
    )


def handle_dashboard_request(
    method: str,
    url: str,
    body: str | bytes | None = None,
    authorization: str | None = None,
    x_og_session: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    accept: str | None = None,
    x_og_ingest_token: str | None = None,
    x_goog_api_key: str | None = None,
    host: str | None = None,
    x_forwarded_proto: str | None = None,
) -> dict[str, Any]:
    """Dispatch dashboard/control-plane HTTP requests through the FastAPI app.

    Used by the thin Mojo route so the static dashboard, control plane,
    SCIM, alerts, observability, and docs share one implementation across
    both server deployments. The Mojo-facing wrapper passes the raw body
    bytes recovered from flare's ``Request.text()`` so binary bodies are
    not double-encoded.
    """
    headers: dict[str, str] = {}
    if authorization:
        headers["authorization"] = authorization
    if x_og_session:
        headers["x-og-session"] = x_og_session
    if content_type:
        headers["content-type"] = content_type
    if request_id:
        headers["x-request-id"] = request_id
    if accept:
        headers["accept"] = accept
    if x_og_ingest_token:
        headers["x-og-ingest-token"] = x_og_ingest_token
    if x_goog_api_key:
        headers["x-goog-api-key"] = x_goog_api_key
    base_url = "http://opengateway.local"
    if host:
        proto = (x_forwarded_proto or "http").split(",", 1)[0].strip() or "http"
        base_url = f"{proto}://{host.strip()}"
    content = body if isinstance(body, bytes) else ((body or "").encode("utf-8") if body else b"")
    try:
        import httpx

        async def _call() -> Any:
            from opengateway.main import app

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
                return await client.request(
                    method,
                    url,
                    content=content,
                    headers=headers,
                )

        response = asyncio.run(_call())
        response_headers = [
            [name, value]
            for name, value in response.headers.items()
            if name.lower()
            not in {"content-length", "transfer-encoding", "connection", "content-encoding"}
        ]
        return {
            "status": response.status_code,
            "body": response.text,
            "headers": response_headers,
            "raw": True,
        }
    except Exception as exc:
        error = to_gateway_error(exc)
        return {
            "status": error.status,
            "body": json.dumps({"error": {"message": error.message, "code": error.code}}),
            "headers": [["content-type", "application/json"]],
            "raw": True,
        }
