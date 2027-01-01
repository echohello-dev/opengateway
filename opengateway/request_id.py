"""Request ID headers for the FastAPI dev server (ADR-005 §5).

Every response, including errors and streams, carries the same id in
``x-request-id``, ``request-id`` and ``x-og-request-id``. An inbound
``X-Request-Id`` is echoed unchanged; otherwise the id is ``req-`` plus a
monotonic counter, matching flare's ``RequestId`` middleware on the Mojo
server. This is a raw ASGI wrapper so streaming responses are not
buffered.

It also turns an unhandled exception into a coded ``500 internal_error``
envelope, so even crashes carry an ``error.code`` and the request id.
"""

from __future__ import annotations

import json
import re
import time

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from opengateway.errors import GatewayError, openai_error_body, retry_headers

logger = structlog.get_logger()

_HEADER = b"x-request-id"
_MAX_REQUEST_ID_LENGTH = 128
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:+/=-]{1,128}$")
REQUEST_ID_HEADERS: tuple[bytes, ...] = (b"x-request-id", b"request-id", b"x-og-request-id")


def request_id_from_headers(headers: list[tuple[bytes, bytes]]) -> str:
    """Return a validated inbound id, or a generated ``req-<counter>``.

    Client-supplied ids are for correlation/echo only and never used as a
    trace storage key. Overlong or unsafe values are replaced rather than
    echoed into logs or response headers.
    """
    for key, value in headers:
        if key.lower() == _HEADER and value:
            candidate = value.decode("latin-1").strip()
            if candidate and _SAFE_REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return f"req-{time.perf_counter_ns()}"


def with_request_id(
    headers: list[tuple[bytes, bytes]], request_id: bytes
) -> list[tuple[bytes, bytes]]:
    """Replace any request-id headers with the three canonical ones."""
    kept = [(key, value) for key, value in headers if key.lower() not in REQUEST_ID_HEADERS]
    return kept + [(name, request_id) for name in REQUEST_ID_HEADERS]


class RequestIdMiddleware:
    """Set the request id headers on every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers", [])
        inbound = raw_headers if isinstance(raw_headers, list) else []
        request_id = request_id_from_headers(inbound)
        encoded = request_id.encode("latin-1")
        state = scope.get("state")
        if isinstance(state, dict):
            state["request_id"] = request_id
        else:
            scope["state"] = {"request_id": request_id}
        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = with_request_id(list(message.get("headers", [])), encoded)
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if started:
                raise
            logger.exception("unhandled_error", request_id=request_id)
            await _send_internal_error(send_wrapper)


async def _send_internal_error(send: Send) -> None:
    error = GatewayError("internal error", code="internal_error")
    body = json.dumps(openai_error_body(error)).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    headers += [(k.encode(), v.encode()) for k, v in retry_headers(error).items()]
    await send({"type": "http.response.start", "status": error.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
