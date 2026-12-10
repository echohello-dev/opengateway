"""``X-Request-Id`` for the FastAPI dev server.

flare's ``RequestId`` middleware already does this on the Mojo server:
echo an inbound id, or generate ``req-`` plus a monotonic counter when
the header is missing or empty. This module is the FastAPI counterpart.
It is a raw ASGI wrapper so streaming responses are not buffered.
"""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_HEADER = b"x-request-id"


def request_id_from_headers(headers: list[tuple[bytes, bytes]]) -> str:
    """Return the inbound id, or a generated ``req-<counter>`` when absent."""
    for key, value in headers:
        if key.lower() == _HEADER and value:
            return value.decode("latin-1")
    return f"req-{time.perf_counter_ns()}"


class RequestIdMiddleware:
    """Set ``X-Request-Id`` on every HTTP response."""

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

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = message.get("headers", [])
                headers = [(key, value) for key, value in existing if key.lower() != _HEADER]
                headers.append((_HEADER, encoded))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)
