"""Typed gateway errors and the ADR-005 retry contract."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Status and retryability mirror docs/errors.md and opengateway/errors.py.
ERROR_SPECS: dict[str, tuple[int, bool]] = {
    "invalid_request": (400, False),
    "invalid_json": (400, False),
    "invalid_strategy": (400, False),
    "invalid_api_key": (401, False),
    "budget_exceeded": (402, False),
    "permission_denied": (403, False),
    "key_disabled": (403, False),
    "key_expired": (403, False),
    "session_required": (403, False),
    "price_unavailable": (403, False),
    "model_not_found": (404, False),
    "not_found": (404, False),
    "method_not_allowed": (405, False),
    "review_required": (409, False),
    "setting_pinned": (409, False),
    "unsupported": (422, False),
    "provider_not_served": (422, False),
    "rate_limited": (429, True),
    "internal_error": (500, True),
    "upstream_error": (502, True),
    "invalid_upstream_response": (502, True),
    "structured_output_failed": (502, False),
    "provider_unavailable": (503, True),
    "limits_unavailable": (503, True),
    "continuation_unavailable": (503, True),
    "provider_not_configured": (503, False),
    "provider_adapter_missing": (503, False),
    "provider_timeout": (504, True),
}

_CODE_FOR_STATUS = {
    400: "invalid_request",
    401: "invalid_api_key",
    402: "budget_exceeded",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    409: "review_required",
    422: "unsupported",
    429: "rate_limited",
    500: "internal_error",
    502: "upstream_error",
    503: "provider_unavailable",
    504: "provider_timeout",
}


def code_for_status(status: int) -> str:
    if status in _CODE_FOR_STATUS:
        return _CODE_FOR_STATUS[status]
    return "invalid_request" if 400 <= status < 500 else "internal_error"


def is_retryable_status(status: int) -> bool:
    return status in {408, 425, 429, 500, 502, 503, 504}


class GatewayError(Exception):
    """An error returned by the gateway or a provider.

    ``status`` is the HTTP status, ``code`` the stable gateway code,
    ``provider_details`` carries provider/envelope detail when present, and
    ``retryable`` follows the gateway's ``x-should-retry`` contract.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 500,
        code: str | None = None,
        type: str | None = None,
        param: str | None = None,
        request_id: str | None = None,
        retryable: bool | None = None,
        retry_after_seconds: float | None = None,
        provider_details: dict[str, Any] | None = None,
        limit: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: Any = None,
        dialect: str | None = None,
        provider: str | None = None,
    ) -> None:
        super().__init__(message)
        resolved_code = code or code_for_status(status)
        spec = ERROR_SPECS.get(resolved_code)
        self.message = message
        self.status = status
        self.code = resolved_code
        self.type = type
        self.param = param
        self.request_id = request_id
        self.retryable = (
            retryable
            if retryable is not None
            else (spec[1] if spec is not None else is_retryable_status(status))
        )
        self.retry_after_seconds = retry_after_seconds
        self.provider = provider
        self.provider_details = dict(provider_details or {})
        self.limit = limit
        self.headers = dict(headers or {})
        self.body = body
        self.dialect = dialect

    def __str__(self) -> str:
        detail = f" [{self.code}]" if self.code else ""
        return f"{self.message}{detail}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "status": self.status,
            "code": self.code,
            "type": self.type,
            "param": self.param,
            "request_id": self.request_id,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            "provider": self.provider,
            "provider_details": self.provider_details,
            "limit": self.limit,
        }


@dataclass
class AttemptFailure:
    route: str
    provider: str | None
    model: str
    dialect: str
    attempt: int
    error: GatewayError
    dispatched: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def code(self) -> str:
        return self.error.code

    @property
    def status(self) -> int:
        return self.error.status

    @property
    def retryable(self) -> bool:
        return self.error.retryable

    @property
    def param(self) -> str | None:
        return self.error.param

    def to_dict(self) -> dict[str, Any]:
        # Metadata only: never include prompt or message content.
        return {
            "route": self.route,
            "provider": self.provider,
            "model": self.model,
            "dialect": self.dialect,
            "attempt": self.attempt,
            "code": self.error.code,
            "status": self.error.status,
            "retryable": self.error.retryable,
            "dispatched": self.dispatched,
            "request_id": self.error.request_id,
        }


class AllRoutesFailedError(Exception):
    """Every route in the core router failed.

    ``attempts`` carries every per-attempt failure, including routes that
    were skipped before dispatch because of capability declarations.
    """

    def __init__(self, attempts: list[AttemptFailure], message: str | None = None) -> None:
        self.attempts = list(attempts)
        summary = ", ".join(f"{a.route}:{a.code}" for a in self.attempts) or "no routes"
        super().__init__(message or f"all routes failed ({summary})")
        self.last_error = self.attempts[-1].error if self.attempts else None

    def __str__(self) -> str:
        summary = ", ".join(f"{a.route}:{a.code}" for a in self.attempts) or "no routes"
        return f"all routes failed ({summary})"


class StructuredOutputParseError(GatewayError):
    """Client-side JSON/typed parsing failure for structured output."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        super().__init__(
            message,
            status=502,
            code="structured_output_failed",
            retryable=False,
        )
        self.cause = cause


def parse_retry_after(headers: Mapping[str, str]) -> float | None:
    h = {str(k).lower(): str(v) for k, v in headers.items()}
    if "retry-after-ms" in h:
        try:
            return max(0.0, float(h["retry-after-ms"]) / 1000.0)
        except ValueError:
            pass
    if "retry-after" in h:
        try:
            return max(0.0, float(h["retry-after"]))
        except ValueError:
            pass
    return None


def parse_error_body(
    body: Any,
) -> tuple[str, str | None, str | None, str | None, dict[str, Any], Any]:
    """Extract (message, code, type, param, provider_details, limit) from a body."""

    raw = body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        try:
            raw = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return body.strip() or "request failed", None, None, None, {}, None
    if not isinstance(raw, dict):
        return "request failed", None, None, None, {}, None

    envelope = raw.get("error")
    details: dict[str, Any] = {}
    if not isinstance(envelope, dict):
        # Non-standard error objects still expose useful fields.
        envelope = raw if raw.get("message") else {}
    message = str(
        envelope.get("message") or raw.get("message") or envelope.get("status") or "request failed"
    )
    type_value = envelope.get("type") or envelope.get("status")
    type_str = str(type_value) if isinstance(type_value, str) else None
    param = envelope.get("param") if isinstance(envelope.get("param"), str) else None
    code: str | None = None
    raw_code = envelope.get("code")
    if (
        isinstance(raw_code, str)
        and raw_code in ERROR_SPECS
        or isinstance(raw_code, str)
        and raw_code
        and raw_code
        not in {
            "invalid_request_error",
            "authentication_error",
            "permission_error",
            "not_found_error",
            "rate_limit_error",
            "upstream_error",
            "api_error",
            "overloaded_error",
            "billing_error",
            "insufficient_quota",
            "configuration_error",
            "internal_error",
        }
    ):
        code = raw_code

    # Gemini: gateway code lives in details[0].reason.
    gemini_details = envelope.get("details")
    if isinstance(gemini_details, list):
        details["details"] = gemini_details
        for item in gemini_details:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                reason = item["reason"]
                if reason in ERROR_SPECS or code is None:
                    code = reason
                break
    elif gemini_details is not None:
        details["details"] = gemini_details

    for key in ("provider", "upstream", "upstream_provider", "provider_code", "provider_error"):
        if key in envelope:
            details[key] = envelope[key]
    if "limit" in envelope:
        details["limit"] = envelope["limit"]
    elif isinstance(raw.get("limit"), dict):
        details["limit"] = raw["limit"]
    limit = details.get("limit") if isinstance(details.get("limit"), dict) else None
    if limit is None and isinstance(envelope.get("limit"), dict):
        limit = envelope["limit"]

    # Anthropic top-level request_id.
    if isinstance(raw.get("request_id"), str):
        details.setdefault("request_id", raw["request_id"])
    return message, code, type_str, param, details, limit


def parse_gateway_error(
    status: int,
    body: Any,
    headers: Mapping[str, str] | None = None,
    *,
    dialect: str | None = None,
    provider_hint: str | None = None,
) -> GatewayError:
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    message, body_code, type_str, param, details, limit = parse_error_body(body)
    header_code = h.get("x-og-error-code")
    code = header_code if header_code in ERROR_SPECS else body_code
    if code is None:
        code = code_for_status(status)
    if provider_hint:
        details.setdefault("provider_hint", provider_hint)
    if "x-og-available-providers" in h:
        details["available_providers"] = [
            item.strip() for item in h["x-og-available-providers"].split(",") if item.strip()
        ]
    if "x-og-model-trust" in h:
        details.setdefault("model_trust", h["x-og-model-trust"])
    if "x-og-degradation" in h:
        with contextlib.suppress(json.JSONDecodeError):
            details.setdefault("degradation", json.loads(h["x-og-degradation"]))
    retryable: bool | None = None
    if h.get("x-should-retry") in {"true", "false"}:
        retryable = h["x-should-retry"] == "true"
    retry_after = parse_retry_after(h)
    request_id = (
        h.get("x-request-id")
        or h.get("request-id")
        or h.get("x-og-request-id")
        or (details.get("request_id") if isinstance(details.get("request_id"), str) else None)
    )
    provider = (
        details.get("provider") if isinstance(details.get("provider"), str) else provider_hint
    )
    return GatewayError(
        message,
        status=status,
        code=code,
        type=type_str,
        param=param,
        request_id=request_id,
        retryable=retryable,
        retry_after_seconds=retry_after,
        provider_details=details,
        limit=limit,
        headers=dict(h),
        body=body,
        dialect=dialect,
        provider=provider,
    )


def error_from_payload(payload: dict[str, Any], *, dialect: str | None = None) -> GatewayError:
    """Build a GatewayError from an in-stream error frame (HTTP 200)."""

    _, code, _, _, _, _ = parse_error_body(payload)
    status = ERROR_SPECS[code][0] if code in ERROR_SPECS else 502
    return parse_gateway_error(status, payload, {}, dialect=dialect)
