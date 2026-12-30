"""Shared httpx transport shims for CLI tests."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi.testclient import TestClient


class TestClientTransport(httpx.BaseTransport):
    __test__ = False
    """Forward httpx requests through a FastAPI TestClient synchronously."""

    def __init__(self, client: TestClient, hook: Any = None) -> None:
        self.client = client
        self.hook = hook
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.hook is not None:
            self.hook(request)
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in {"host", "content-length"}
        }
        parts = urlsplit(str(request.url))
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        response = self.client.request(
            request.method,
            path,
            headers=headers,
            content=request.content,
            follow_redirects=False,
        )
        return httpx.Response(
            response.status_code,
            headers=dict(response.headers),
            content=response.content,
            request=request,
        )


class StubTransport(httpx.BaseTransport):
    """Return canned responses or raise a transport error for CLI mapping tests."""

    def __init__(self, responder: Any) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self.responder(request)
        if isinstance(result, Exception):
            raise result
        status, headers, body = result
        if isinstance(body, (dict, list)):
            return httpx.Response(status, headers=headers, json=body, request=request)
        return httpx.Response(status, headers=headers, content=body, request=request)
