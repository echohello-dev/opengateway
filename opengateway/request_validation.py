"""Shared bounded request body reading, decompression, content-type and depth validation.

Every FastAPI route that accepts a JSON body goes through this module, and the
Mojo bridge uses the same byte helpers so both servers enforce the same limits:

* raw request body size (``MAX_JSON_BODY_BYTES``)
* decoded/decompressed body size (``MAX_DECOMPRESSED_BODY_BYTES``)
* compression expansion ratio and encoding-layer count (zip-bomb protection)
* allowlisted media types for JSON endpoints (``application/json`` and
  ``application/*+json`` by default)
* JSON nesting depth (``MAX_JSON_DEPTH``)

Content-Encoding ``gzip``/``x-gzip``, ``deflate`` and ``br`` are supported
(subject to bounded streaming decompression). Unknown encodings, multiple
encoding layers and malformed/truncated streams fail closed.
"""

from __future__ import annotations

import json
import zlib
from collections.abc import Collection
from typing import Any, cast

from fastapi import Request

from opengateway.config import get_settings
from opengateway.errors import GatewayError, InvalidJsonError, InvalidRequestError

_JSON_CONTENT_TYPES = frozenset({"application/json"})
_MAX_RATIO_FLOOR_BYTES = 1024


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


def _media_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def validate_content_type(
    content_type: str | None,
    allowed: Collection[str],
    *,
    field: str = "content type",
) -> str:
    """Validate a media type against an allowlist.

    A configured ``application/json`` entry also accepts any
    ``application/*+json`` vendor type. ``*/*`` disables the check.
    """
    allowed_norm = {_media_type(item) for item in allowed if item}
    if "*/*" in allowed_norm:
        return _media_type(content_type)
    media_type = _media_type(content_type)
    if not media_type:
        raise InvalidRequestError(
            f"missing {field}; expected one of: {', '.join(sorted(allowed_norm))}"
        )
    if media_type in allowed_norm:
        return media_type
    if (
        "application/json" in allowed_norm
        and media_type.startswith("application/")
        and media_type.endswith("+json")
    ):
        return media_type
    raise InvalidRequestError(f"unsupported {field}: {media_type}")


def _content_encodings(content_encoding: str | None) -> list[str]:
    if not content_encoding:
        return []
    values = [part.strip().lower() for part in content_encoding.split(",") if part.strip()]
    return [value for value in values if value and value != "identity"]


def decode_body_bytes(
    raw: bytes,
    *,
    content_encoding: str | None = None,
    content_type: str | None = None,
    allowed_content_types: Collection[str] | None = None,
    raw_limit: int | None = None,
    decompressed_limit: int | None = None,
    max_ratio: float | None = None,
) -> bytes:
    """Validate media type, raw size and bounded decompression for a body."""
    settings = get_settings()
    limit = int(raw_limit if raw_limit is not None else settings.max_json_body_bytes)
    if raw and len(raw) > limit:
        raise InvalidRequestError(f"request body exceeds maximum size ({limit} bytes)")
    if raw and allowed_content_types is not None:
        validate_content_type(content_type, allowed_content_types)
    encodings = _content_encodings(content_encoding)
    if not encodings or not raw:
        return raw
    if len(encodings) > int(settings.max_content_encoding_layers):
        raise InvalidRequestError(
            "request body uses too many content-encoding layers "
            f"(maximum {settings.max_content_encoding_layers})"
        )
    encoding = encodings[0]
    if encoding not in {"gzip", "x-gzip", "deflate", "br", "brotli"}:
        raise InvalidRequestError(f"unsupported content encoding: {encoding}")

    decoded_limit = int(
        decompressed_limit
        if decompressed_limit is not None
        else settings.max_decompressed_body_bytes
    )
    ratio_limit = float(max_ratio if max_ratio is not None else settings.max_compression_ratio)
    chunks: list[bytes] = []
    total = 0

    def emit(piece: bytes) -> None:
        nonlocal total
        if not piece:
            return
        total += len(piece)
        if total > decoded_limit:
            raise InvalidRequestError(
                f"decompressed request body exceeds maximum size ({decoded_limit} bytes)"
            )
        if ratio_limit > 0 and total > max(_MAX_RATIO_FLOOR_BYTES, int(len(raw) * ratio_limit)):
            raise InvalidRequestError(
                "compressed request body expansion exceeds maximum compression ratio"
            )
        chunks.append(piece)

    step = 64 * 1024
    try:
        if encoding in {"gzip", "x-gzip"}:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            for offset in range(0, len(raw), step):
                piece = raw[offset : offset + step]
                while piece:
                    remaining = decoded_limit - total + 1
                    out = decoder.decompress(piece, max(1, remaining))
                    emit(out)
                    piece = decoder.unconsumed_tail
            emit(decoder.flush())
            if not decoder.eof:
                raise InvalidRequestError("compressed request body is truncated")
        elif encoding == "deflate":
            zlib_decoder = zlib.decompressobj()
            try:
                for offset in range(0, len(raw), step):
                    piece = raw[offset : offset + step]
                    while piece:
                        remaining = decoded_limit - total + 1
                        out = zlib_decoder.decompress(piece, max(1, remaining))
                        emit(out)
                        piece = zlib_decoder.unconsumed_tail
                emit(zlib_decoder.flush())
                if not zlib_decoder.eof:
                    raise InvalidRequestError("compressed request body is truncated")
            except zlib.error as retry_exc:
                # Some clients send raw deflate (RFC 1951) without the zlib
                # wrapper. Retry from scratch with negative window bits.
                chunks.clear()
                total = 0
                raw_decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                for offset in range(0, len(raw), step):
                    piece = raw[offset : offset + step]
                    while piece:
                        remaining = decoded_limit - total + 1
                        out = raw_decoder.decompress(piece, max(1, remaining))
                        emit(out)
                        piece = raw_decoder.unconsumed_tail
                emit(raw_decoder.flush())
                if not raw_decoder.eof:
                    raise InvalidRequestError("compressed request body is truncated") from retry_exc
        else:
            try:
                import brotli  # type: ignore[import-not-found]
            except ImportError as exc:
                raise InvalidRequestError(
                    "brotli content encoding is not supported in this installation"
                ) from exc
            decompressor = brotli.Decompressor()
            process = (
                decompressor.process
                if hasattr(decompressor, "process")
                else decompressor.decompress
            )
            brotli_step = 4096
            for offset in range(0, len(raw), brotli_step):
                emit(bytes(process(raw[offset : offset + brotli_step])))
            if hasattr(decompressor, "is_finished") and not decompressor.is_finished():
                raise InvalidRequestError("compressed request body is truncated")
    except zlib.error as exc:
        raise InvalidRequestError("compressed request body is invalid") from exc
    except InvalidRequestError:
        raise
    except Exception as exc:
        raise InvalidRequestError("compressed request body is invalid") from exc
    return b"".join(chunks)


async def read_body_limited(
    request: Request,
    *,
    limit: int | None = None,
    allowed_content_types: Collection[str] | None = None,
    max_decompressed_bytes: int | None = None,
    max_ratio: float | None = None,
) -> bytes:
    """Read a request body, rejecting oversized, unsupported or bomb payloads."""
    settings = get_settings()
    if limit is None:
        limit = settings.max_json_body_bytes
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
    raw = b"".join(chunks)
    if not raw:
        return raw
    decompressed_limit = max_decompressed_bytes
    if decompressed_limit is None and limit != settings.max_json_body_bytes:
        decompressed_limit = max(int(settings.max_decompressed_body_bytes), int(limit))
    return decode_body_bytes(
        raw,
        content_encoding=request.headers.get("content-encoding"),
        content_type=request.headers.get("content-type"),
        allowed_content_types=allowed_content_types,
        raw_limit=limit,
        decompressed_limit=decompressed_limit,
        max_ratio=max_ratio,
    )


def json_content_types() -> tuple[str, ...]:
    settings = get_settings()
    values = [str(item) for item in settings.json_content_types if str(item).strip()]
    return tuple(values or _JSON_CONTENT_TYPES)


async def read_json_object(request: Request) -> dict[str, Any]:
    raw = await read_body_limited(request, allowed_content_types=json_content_types())
    return cast(dict[str, Any], parse_json_bytes(raw))


def decode_json_bytes(
    raw: bytes,
    *,
    content_type: str | None = None,
    content_encoding: str | None = None,
    enforce_content_type: bool = False,
) -> dict[str, Any]:
    """Byte-level JSON body validation used by the Mojo Python bridge."""
    settings = get_settings()
    if len(raw) > settings.max_json_body_bytes:
        raise InvalidRequestError(
            f"request body exceeds maximum size ({settings.max_json_body_bytes} bytes)"
        )
    if not raw:
        return cast(dict[str, Any], parse_json_bytes(raw))
    allowed = json_content_types() if enforce_content_type or content_type is not None else None
    decoded = decode_body_bytes(
        raw,
        content_encoding=content_encoding,
        content_type=content_type,
        allowed_content_types=allowed,
    )
    return cast(dict[str, Any], parse_json_bytes(decoded))


def invalid_json_or_gateway(exc: Exception) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    return InvalidRequestError("invalid request body")
