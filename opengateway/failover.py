"""Failover failure classes, attempt caps and request pre-filters (ADR-007).

Fallback decisions never inspect error message text. Provider failures are
classified from structured exception types, HTTP status and structured
upstream error codes/types only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from opengateway.errors import GatewayError, InvalidRequestError

FailureClass = Literal[
    "rate-limited",
    "timeout",
    "provider-unavailable",
    "transport-error",
    "context-length-exceeded",
]

FAILURE_CLASSES: tuple[str, ...] = (
    "rate-limited",
    "timeout",
    "provider-unavailable",
    "transport-error",
    "context-length-exceeded",
)
MAX_NATIVE_ATTEMPTS = 16
MIN_NATIVE_ATTEMPTS = 1
CONTINUATION_MAX_RETRIES = 3
MAX_ATTEMPTS_HEADER = "x-og-max-attempts"

_RATE_LIMIT_CODES = frozenset(
    {"rate_limit_exceeded", "rate_limited", "rate_limit_error", "too_many_requests"}
)
_TIMEOUT_CODES = frozenset(
    {"timeout", "provider_timeout", "request_timeout", "deadline_exceeded", "timeout_error"}
)
_UNAVAILABLE_CODES = frozenset(
    {
        "provider_unavailable",
        "service_unavailable",
        "overloaded",
        "overloaded_error",
        "server_overloaded",
        "model_overloaded",
    }
)
_CONTEXT_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_window_exceeded",
        "prompt_too_long",
        "context_too_long",
        "input_too_long",
    }
)
_ROUTE_MODEL_404_CODES = frozenset(
    {
        "model_not_found",
        "route_not_found",
        "model_unavailable",
        "deployment_not_found",
        "endpoint_not_found",
        "model_not_available",
        "unknown_model",
    }
)
_PRIVATE_RESOURCE_MARKERS = (
    "private",
    "resource",
    "permission",
    "forbidden",
    "access_denied",
    "unauthorized",
)


@dataclass(frozen=True, slots=True)
class _StructuredError:
    code: str | None
    type: str | None
    param: str | None
    reasons: tuple[str, ...]


def _string_field(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def _structured_error_from_response(exc: httpx.HTTPStatusError) -> _StructuredError | None:
    """Extract structured error code/type/param without ever reading message text."""
    try:
        response = exc.response
        if response is None:
            return None
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, Mapping):
        return None
    error = payload.get("error")
    code: str | None = None
    err_type: str | None = None
    param: str | None = None
    reasons: list[str] = []
    if isinstance(error, Mapping):
        code = _string_field(error.get("code"))
        err_type = _string_field(error.get("type"))
        param = _string_field(error.get("param"))
        details = error.get("details")
        if isinstance(details, list):
            for detail in details:
                if isinstance(detail, Mapping):
                    reason = _string_field(detail.get("reason"))
                    if reason:
                        reasons.append(reason)
                    detail_code = _string_field(detail.get("code"))
                    if detail_code:
                        reasons.append(detail_code)
    else:
        code = _string_field(payload.get("code"))
        err_type = _string_field(payload.get("type"))
        param = _string_field(payload.get("param"))
    if code is None and err_type is None and not reasons:
        return None
    return _StructuredError(code=code, type=err_type, param=param, reasons=tuple(reasons))


def _is_private_or_resource(info: _StructuredError) -> bool:
    tokens = [value for value in (info.code, info.type, *info.reasons) if value]
    if any("resource" in token for token in tokens):
        return True
    return any(marker in token for token in tokens for marker in _PRIVATE_RESOURCE_MARKERS)


def _classify_structured(info: _StructuredError) -> FailureClass | None:
    tokens = [value for value in (info.code, info.type, *info.reasons) if value]
    token_set = set(tokens)
    if token_set & _CONTEXT_CODES:
        return "context-length-exceeded"
    if _is_private_or_resource(info):
        return None
    if token_set & _RATE_LIMIT_CODES:
        return "rate-limited"
    if token_set & _TIMEOUT_CODES:
        return "timeout"
    if token_set & _UNAVAILABLE_CODES:
        return "provider-unavailable"
    if token_set & _ROUTE_MODEL_404_CODES:
        return "provider-unavailable"
    if info.type == "not_found_error" and info.param == "model":
        return "provider-unavailable"
    return None


def classify_failure(exc: BaseException) -> FailureClass | None:
    """Return the ADR-007 failure class for ``exc``, or ``None`` for no fallback.

    Message text is deliberately never consulted.
    """
    if isinstance(exc, GatewayError):
        code = exc.code
        if code == "rate_limited":
            return "rate-limited"
        if code == "provider_timeout":
            return "timeout"
        if code in {"provider_unavailable", "upstream_error"}:
            return "provider-unavailable"
        if code == "invalid_strategy":
            return None
        return None
    if isinstance(exc, httpx.HTTPStatusError):
        structured = _structured_error_from_response(exc)
        if structured is not None:
            explicit = _classify_structured(structured)
            if explicit is not None:
                return explicit
            # Structured private/resource 404s must never fall back, even
            # though the status alone could look transient.
            if _is_private_or_resource(structured):
                return None
        status = exc.response.status_code if exc.response is not None else 0
        if status == 429:
            return "rate-limited"
        if status in {408, 504}:
            return "timeout"
        if status in {500, 502, 503, 529}:
            return "provider-unavailable"
        if status == 404:
            # Unstructured or non-route 404s (private/provider resources)
            # never fall back.
            return None
        return None
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, (TimeoutError,)):
        return "timeout"
    if isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            ConnectionError,
        ),
    ):
        return "transport-error"
    return None


def is_fallback_error(exc: BaseException) -> bool:
    return classify_failure(exc) is not None


def validate_max_attempts(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequestError("max native attempts must be an integer between 1 and 16")
    if value < MIN_NATIVE_ATTEMPTS or value > MAX_NATIVE_ATTEMPTS:
        raise InvalidRequestError("max native attempts must be between 1 and 16")
    return int(value)


def parse_max_attempts_header(header_value: str | None) -> int | None:
    """Parse ``x-og-max-attempts``; missing/empty means use server config."""
    if header_value is None or not header_value.strip():
        return None
    try:
        parsed = int(header_value.strip())
    except ValueError as exc:
        raise InvalidRequestError("x-og-max-attempts must be an integer between 1 and 16") from exc
    return validate_max_attempts(parsed)


def effective_targets(targets: Sequence[Any], max_attempts: int) -> tuple[Any, ...]:
    """Slice targets so a 1-attempt cap disables provider fallback."""
    validate_max_attempts(max_attempts)
    return tuple(targets)[:max_attempts]


def is_continuation_request(body: Mapping[str, Any]) -> bool:
    """True when the request continues an existing conversation."""
    if body.get("continuation") is True:
        return True
    if body.get("previous_response_id") or body.get("conversation_id"):
        return True
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, Mapping) and message.get("role") == "assistant":
                return True
    return False


_MEDIA_PART_TYPES = frozenset(
    {
        "image_url",
        "input_image",
        "image",
        "file",
        "input_file",
        "file_url",
        "audio",
        "input_audio",
        "video",
    }
)
_STORED_CONTEXT_FIELDS = (
    "previous_response_id",
    "conversation_id",
    "stored_context",
    "file_id",
)


def is_self_contained_text_request(body: Mapping[str, Any]) -> bool:
    """True when context-window pre-filtering is safe for this request.

    Media parts, stored conversation state and malformed message shapes skip
    pre-filtering, matching ADR-007 §6.
    """
    for field in _STORED_CONTEXT_FIELDS:
        if body.get(field):
            return False
    if body.get("files"):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if not isinstance(message, Mapping):
            return False
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            return False
        for part in content:
            if not isinstance(part, Mapping):
                return False
            part_type = part.get("type")
            if part_type in _MEDIA_PART_TYPES:
                return False
            if part_type not in {"text", "input_text"}:
                return False
            if not isinstance(part.get("text"), str):
                return False
    return True


def context_window_allows(
    body: Mapping[str, Any], context_window: int | None
) -> tuple[bool, int | None]:
    """Return ``(allowed, estimated_tokens)`` for context-window pre-filtering.

    Self-contained text requests are filtered when a window is known;
    media, stored context and unknown windows are never filtered.
    """
    if not is_self_contained_text_request(body):
        return True, None
    from opengateway.fidelity import context_window_tokens

    estimated = context_window_tokens(body.get("messages"))
    if context_window is None or context_window <= 0:
        return True, estimated
    return estimated <= context_window, estimated


def attempt_failure_class(exc: BaseException) -> str | None:
    err = classify_failure(exc)
    return str(err) if err is not None else None
