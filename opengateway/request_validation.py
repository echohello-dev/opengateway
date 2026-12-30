"""Shared bounded JSON body reading and depth validation."""

from __future__ import annotations

import json
from typing import Any, cast

from fastapi import Request

from opengateway.config import get_settings
from opengateway.errors import GatewayError, InvalidJsonError, InvalidRequestError


def check_json_depth(value: Any, max_depth: int) -> None:
    """Raise InvalidRequestError when JSON nesting exceeds ``max_depth``."""
    if max_depth <= 0:
        return
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise InvalidRequestError(f"request body nesting exceeds maximum depth ({max_depth})")
        if isinstance(current, dict):
            for item in current.values():
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))


def parse_json_bytes(
    raw: bytes,
    *,
    empty_error: str = "empty request body",
    require_object: bool = True,
) -> Any:
    if not raw:
        raise InvalidJsonError(empty_error)
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    check_json_depth(payload, get_settings().max_json_depth)
    if require_object and not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return payload


def parse_json_text(text: str, *, empty_error: str = "empty request body") -> dict[str, Any]:
    if not text:
        raise InvalidJsonError(empty_error)
    if len(text.encode("utf-8")) > get_settings().max_json_body_bytes:
        raise InvalidRequestError("request body exceeds maximum size")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    check_json_depth(payload, get_settings().max_json_depth)
    if not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return cast(dict[str, Any], payload)


async def read_body_limited(request: Request, *, limit: int | None = None) -> bytes:
    """Read a request body, rejecting payloads over the configured limit."""
    if limit is None:
        limit = get_settings().max_json_body_bytes
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                raise InvalidRequestError(f"request body exceeds maximum size ({limit} bytes)")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise InvalidRequestError(f"request body exceeds maximum size ({limit} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_json_object(request: Request) -> dict[str, Any]:
    raw = await read_body_limited(request)
    return cast(dict[str, Any], parse_json_bytes(raw))


def invalid_json_or_gateway(exc: Exception) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    return InvalidRequestError("invalid request body")
