"""Stable error-code taxonomy and dialect-native error envelopes (ADR-005).

Every gateway failure carries a snake_case ``code`` from :data:`ERROR_CODES`.
The code fixes the HTTP status, the retry guidance headers and the
dialect-specific ``type`` / ``status`` fields. Clients branch on the code;
the status stays for transport and SDK compatibility.

Both servers build their error responses here, so the FastAPI dev server
and the Mojo bridge return byte-identical bodies and the same headers.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Literal

import httpx

Dialect = Literal["openai", "anthropic", "gemini", "responses"]


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """One row of the error table."""

    code: str
    status: int
    retryable: bool
    # OpenAI-dialect ``error.type``. Kept equal to the pre-ADR-005 values
    # so callers matching on ``type`` keep working.
    openai_type: str
    anthropic_type: str
    gemini_status: str
    description: str


def _spec(
    code: str,
    status: int,
    retryable: bool,
    openai_type: str,
    anthropic_type: str,
    gemini_status: str,
    description: str,
) -> ErrorSpec:
    return ErrorSpec(
        code, status, retryable, openai_type, anthropic_type, gemini_status, description
    )


# The complete, documented error table. ``docs/errors.md`` mirrors it and
# ``tests/test_error_taxonomy.py`` keeps the two in sync.
ERROR_CODES: dict[str, ErrorSpec] = {
    spec.code: spec
    for spec in (
        _spec(
            "invalid_request",
            400,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "INVALID_ARGUMENT",
            "Request is missing a required field or a field has the wrong shape.",
        ),
        _spec(
            "invalid_json",
            400,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "INVALID_ARGUMENT",
            "Request body is empty, is not JSON, or is not a JSON object.",
        ),
        _spec(
            "invalid_api_key",
            401,
            False,
            "authentication_error",
            "authentication_error",
            "UNAUTHENTICATED",
            "API key is missing, malformed, unknown or revoked.",
        ),
        _spec(
            "budget_exceeded",
            402,
            False,
            "insufficient_quota",
            "billing_error",
            "FAILED_PRECONDITION",
            "Key's token budget or per-request cost cap would be exceeded.",
        ),
        _spec(
            "permission_denied",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "Key is not allowed to use the requested model or endpoint.",
        ),
        _spec(
            "guardrail_blocked",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "A configured input or output guardrail blocked the request.",
        ),
        _spec(
            "key_disabled",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "Key exists but is disabled or suspended. Reserved.",
        ),
        _spec(
            "key_expired",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "Key exists but has expired.",
        ),
        _spec(
            "session_required",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "A signed-in dashboard session is required for this sensitive operation.",
        ),
        _spec(
            "sso_required",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "Local dashboard session sign-in is disabled because SSO is required.",
        ),
        _spec(
            "price_unavailable",
            403,
            False,
            "permission_error",
            "permission_error",
            "PERMISSION_DENIED",
            "A cost-governed key requested a model with no known price. Reserved.",
        ),
        _spec(
            "invalid_strategy",
            400,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "INVALID_ARGUMENT",
            "A routing strategy definition is invalid or unsupported.",
        ),
        _spec(
            "model_not_found",
            404,
            False,
            "invalid_request_error",
            "not_found_error",
            "NOT_FOUND",
            "No route or provider serves the requested model.",
        ),
        _spec(
            "not_found",
            404,
            False,
            "invalid_request_error",
            "not_found_error",
            "NOT_FOUND",
            "No such endpoint.",
        ),
        _spec(
            "method_not_allowed",
            405,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "UNIMPLEMENTED",
            "Endpoint exists but does not accept this HTTP method.",
        ),
        _spec(
            "review_required",
            409,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "ABORTED",
            "Request needs operator review before it can run. Reserved.",
        ),
        _spec(
            "email_taken",
            409,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "ABORTED",
            "A user or invite with this email already exists.",
        ),
        _spec(
            "managed_by_scim",
            409,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "ABORTED",
            "The user is managed by SCIM and cannot be changed through manual control-plane operations.",
        ),
        _spec(
            "setting_pinned",
            409,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "FAILED_PRECONDITION",
            "A runtime toggle cannot change a setting pinned by the environment.",
        ),
        _spec(
            "unsupported",
            422,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "INVALID_ARGUMENT",
            "A requested field or feature is not supported by the route. See strict fidelity.",
        ),
        _spec(
            "provider_not_served",
            422,
            False,
            "invalid_request_error",
            "invalid_request_error",
            "INVALID_ARGUMENT",
            "The requested provider does not serve this model. Reserved.",
        ),
        _spec(
            "rate_limited",
            429,
            True,
            "rate_limit_error",
            "rate_limit_error",
            "RESOURCE_EXHAUSTED",
            "Per-key or gateway request rate exceeded. Honour retry-after.",
        ),
        _spec(
            "internal_error",
            500,
            True,
            "internal_error",
            "api_error",
            "INTERNAL",
            "Unexpected gateway failure.",
        ),
        _spec(
            "upstream_error",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Upstream provider (and fallback, if any) failed.",
        ),
        _spec(
            "upstream_auth_failed",
            502,
            False,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider rejected the gateway's credential.",
        ),
        _spec(
            "upstream_rate_limited",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider rate limited the gateway.",
        ),
        _spec(
            "upstream_rejected",
            502,
            False,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider rejected the request.",
        ),
        _spec(
            "upstream_unavailable",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider was unreachable or returned a server error.",
        ),
        _spec(
            "upstream_timeout",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider did not answer in time.",
        ),
        _spec(
            "upstream_invalid_response",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Provider returned a response the gateway could not read.",
        ),
        _spec(
            "invalid_upstream_response",
            502,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Upstream returned a response the gateway could not translate. Reserved.",
        ),
        _spec(
            "structured_output_failed",
            502,
            False,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Upstream response did not satisfy the requested structured-output schema.",
        ),
        _spec(
            "provider_unavailable",
            503,
            True,
            "upstream_error",
            "overloaded_error",
            "UNAVAILABLE",
            "Every provider for the model is unavailable. Reserved.",
        ),
        _spec(
            "limits_unavailable",
            503,
            True,
            "rate_limit_error",
            "api_error",
            "UNAVAILABLE",
            "Limit/budget store unreachable and the key fails closed. Reserved.",
        ),
        _spec(
            "continuation_unavailable",
            503,
            True,
            "upstream_error",
            "api_error",
            "UNAVAILABLE",
            "Stored conversation state needed to continue is unavailable. Reserved.",
        ),
        _spec(
            "provider_not_configured",
            503,
            False,
            "configuration_error",
            "api_error",
            "FAILED_PRECONDITION",
            "Routed provider has no API key configured.",
        ),
        _spec(
            "provider_adapter_missing",
            503,
            False,
            "configuration_error",
            "api_error",
            "FAILED_PRECONDITION",
            "Routed provider's adapter module is not installed.",
        ),
        _spec(
            "provider_timeout",
            504,
            True,
            "upstream_error",
            "api_error",
            "DEADLINE_EXCEEDED",
            "Upstream provider did not answer in time. Reserved.",
        ),
    )
}

# Codes that additionally carry ``x-should-retry: false`` because vendor
# SDKs would otherwise loop on them (ADR-005 §4). Every error response
# carries ``x-should-retry`` matching the table; this set is the explicit
# quota/price contract the ADR names.
QUOTA_REFUSAL_CODES = frozenset({"budget_exceeded", "price_unavailable"})

# Default ``retry-after`` for ``rate_limited`` when the limiter cannot say
# when the window frees up.
DEFAULT_RETRY_AFTER_S = 1.0

ERROR_CODE_HEADER = "x-og-error-code"
STRUCTURED_OUTPUT_HEADER = "x-og-structured-output"
STRUCTURED_OUTPUT_FAILURE_FINISH_REASON = "structured_output_failed"

_CODE_FOR_STATUS: dict[int, str] = {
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


UPSTREAM_MESSAGE = "upstream provider error"


def error_envelope(kind: str, message: str, code: str | None = None) -> dict[str, dict[str, str]]:
    """Return the object both servers send for a failed chat request."""
    error = {"message": message, "type": kind}
    if code:
        error["code"] = code
    return {"error": error}


def upstream_envelope(code: str) -> dict[str, dict[str, str]]:
    """Envelope for a provider failure. Upstream detail never reaches the client."""
    return error_envelope("upstream_error", UPSTREAM_MESSAGE, code)


class UpstreamError(RuntimeError):
    """A provider call failed. ``code`` is the stable client-facing cause."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def upstream_error_code(exc: BaseException) -> str:
    """Classify a provider failure into its ``error.code``."""
    if isinstance(exc, UpstreamError):
        return exc.code
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            return "upstream_auth_failed"
        if status == 429:
            return "upstream_rate_limited"
        return "upstream_unavailable" if status >= 500 else "upstream_rejected"
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return "upstream_timeout"
    if isinstance(exc, httpx.TransportError | ConnectionError):
        return "upstream_unavailable"
    if isinstance(exc, json.JSONDecodeError):
        return "upstream_invalid_response"
    return "upstream_error"


def error_spec(code: str) -> ErrorSpec:
    """Return the table row for ``code``; unknown codes are internal errors."""
    return ERROR_CODES.get(code, ERROR_CODES["internal_error"])


def code_for_status(status: int) -> str:
    """Best-effort code for a bare status (framework-raised errors only)."""
    if status in _CODE_FOR_STATUS:
        return _CODE_FOR_STATUS[status]
    if 400 <= status < 500:
        return "invalid_request"
    return "internal_error"


# ── Exceptions ──────────────────────────────────────────────────────────────


class GatewayError(Exception):
    """A gateway failure with a stable ``code`` from :data:`ERROR_CODES`."""

    code = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retry_after_s: float | None = None,
        param: str | None = None,
        extra_headers: dict[str, str] | None = None,
        limit: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.retry_after_s = retry_after_s
        self.param = param
        self.extra_headers = extra_headers or {}
        self.limit = limit

    @property
    def spec(self) -> ErrorSpec:
        return error_spec(self.code)

    @property
    def status(self) -> int:
        return self.spec.status


# The subclasses keep the builtin base the bridge used to raise, so code
# that catches ``PermissionError`` / ``ValueError`` keeps working.


class InvalidApiKeyError(GatewayError, PermissionError):
    code = "invalid_api_key"


class PermissionDeniedError(GatewayError, PermissionError):
    code = "permission_denied"


class BudgetExceededError(GatewayError, PermissionError):
    code = "budget_exceeded"


class PriceUnavailableError(GatewayError, PermissionError):
    code = "price_unavailable"


class RateLimitedError(GatewayError, PermissionError):
    code = "rate_limited"


class LimitsUnavailableError(GatewayError):
    """Budget/limit store is unreachable and the gateway fails closed."""

    code = "limits_unavailable"


class InvalidRequestError(GatewayError, ValueError):
    code = "invalid_request"


class InvalidJsonError(GatewayError, ValueError):
    code = "invalid_json"


class ModelNotFoundError(GatewayError, ValueError):
    code = "model_not_found"


class GuardrailBlockedError(GatewayError, PermissionError):
    code = "guardrail_blocked"


class InvalidStrategyError(GatewayError, ValueError):
    code = "invalid_strategy"


class KeyDisabledError(GatewayError, PermissionError):
    code = "key_disabled"


class KeyExpiredError(GatewayError, PermissionError):
    code = "key_expired"


class SessionRequiredError(GatewayError, PermissionError):
    code = "session_required"


class SsoRequiredError(GatewayError, PermissionError):
    code = "sso_required"


class EmailTakenError(GatewayError, PermissionError):
    code = "email_taken"


class ManagedByScimError(GatewayError, PermissionError):
    code = "managed_by_scim"


class ReviewRequiredError(GatewayError):
    """409 review_required carrying the deterministic review payload."""

    code = "review_required"

    def __init__(
        self,
        message: str,
        *,
        review: dict[str, Any],
        digest: str,
    ) -> None:
        super().__init__(message, code="review_required")
        self.review = review
        self.digest = digest


class ProviderNotServedError(GatewayError, ValueError):
    code = "provider_not_served"

    def __init__(self, message: str, *, available_providers: list[str] | None = None) -> None:
        headers: dict[str, str] = {}
        if available_providers:
            headers["x-og-available-providers"] = ",".join(available_providers)
        super().__init__(message, extra_headers=headers)


class UnsupportedError(GatewayError):
    code = "unsupported"

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(
            f"field '{field}' is not supported by this route: {reason}",
            code="unsupported",
            param=field,
        )
        self.field = field


class StructuredOutputError(GatewayError):
    code = "structured_output_failed"

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"structured output failed schema enforcement: {reason}",
            code="structured_output_failed",
            param="response_format",
        )


class ProviderAdapterMissingError(Exception):
    """A route matched, but that provider's adapter module is not installed."""

    code = "provider_adapter_missing"

    def __init__(self, provider_module: str) -> None:
        self.provider_module = provider_module
        super().__init__(f"provider adapter not installed: {provider_module}")


class ProviderNotConfiguredError(Exception):
    """A route matched, but that provider has no API key configured."""

    code = "provider_not_configured"

    def __init__(self, provider_module: str) -> None:
        self.provider_module = provider_module
        super().__init__(f"no API key configured for provider {provider_module}")


class WorkloadIdentityError(ProviderNotConfiguredError):
    """A configured workload identity principal could not be exchanged.

    Workload identity takes precedence over stored/environment credentials;
    this error deliberately never triggers fallback to a stored key.
    """

    def __init__(self, provider_module: str, reason: str) -> None:
        self.provider_module = provider_module
        self.reason = reason
        Exception.__init__(
            self,
            f"workload identity unavailable for provider {provider_module}: {reason}",
        )


class ProviderCredentialError(ProviderNotConfiguredError):
    """A provider credential exists but could not be resolved/decrypted."""

    def __init__(self, provider_module: str, reason: str) -> None:
        self.provider_module = provider_module
        self.reason = reason
        Exception.__init__(
            self,
            f"provider credential unavailable for provider {provider_module}: {reason}",
        )


def to_gateway_error(exc: BaseException) -> GatewayError:
    """Classify any exception raised on the chat path into a ``GatewayError``.

    Upstream failures never leak provider detail to the client: the
    message is fixed and the original is left for logging.
    """
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, (ProviderAdapterMissingError, ProviderNotConfiguredError)):
        return GatewayError(str(exc), code=exc.code)
    if isinstance(exc, PermissionError):
        # Legacy un-coded PermissionError: keep the old message heuristic.
        msg = str(exc)
        lower = msg.lower()
        if "budget" in lower:
            return BudgetExceededError(msg)
        if "rate limit" in lower:
            return RateLimitedError(msg, retry_after_s=DEFAULT_RETRY_AFTER_S)
        if "model" in lower:
            return PermissionDeniedError(msg)
        return InvalidApiKeyError(msg)
    if isinstance(exc, UpstreamError | httpx.HTTPStatusError | httpx.TransportError):
        return GatewayError(UPSTREAM_MESSAGE, code=upstream_error_code(exc))
    if isinstance(exc, ValueError):
        return InvalidRequestError(str(exc))
    if isinstance(exc, RuntimeError):
        return GatewayError("upstream provider error", code="upstream_error")
    return GatewayError("internal error", code="internal_error")


# ── Headers ─────────────────────────────────────────────────────────────────


def retry_headers(error: GatewayError) -> dict[str, str]:
    """Retry guidance and the dialect-independent code header for ``error``.

    - ``x-should-retry`` on every error, matching the table, so OpenAI and
      Anthropic SDKs follow the gateway's decision instead of the status.
    - ``retry-after`` (whole seconds, rounded up) and ``retry-after-ms`` on
      ``rate_limited``.
    - ``x-og-error-code`` so clients of any dialect can read the code
      without parsing the body.
    """
    spec = error.spec
    headers = {
        ERROR_CODE_HEADER: spec.code,
        "x-should-retry": "true" if spec.retryable else "false",
    }
    if spec.code == "structured_output_failed":
        headers[STRUCTURED_OUTPUT_HEADER] = "failed"
    if error.extra_headers:
        headers.update(error.extra_headers)
    if spec.code == "rate_limited":
        delay = error.retry_after_s if error.retry_after_s is not None else DEFAULT_RETRY_AFTER_S
        delay = max(delay, 0.0)
        headers["retry-after"] = str(max(1, math.ceil(delay)))
        headers["retry-after-ms"] = str(max(1, math.ceil(delay * 1000)))
    return headers


# ── Dialect-native envelopes ────────────────────────────────────────────────


def _attach_limit(payload: dict[str, Any], error: GatewayError) -> dict[str, Any]:
    if error.limit is not None:
        payload["limit"] = error.limit
    return payload


def openai_error_body(error: GatewayError) -> dict[str, Any]:
    """OpenAI shape: ``{"error": {"message", "type", "param", "code"}}``."""
    spec = error.spec
    return {
        "error": _attach_limit(
            {
                "message": error.message,
                "type": spec.openai_type,
                "param": error.param,
                "code": spec.code,
            },
            error,
        )
    }


def anthropic_error_body(error: GatewayError, request_id: str | None = None) -> dict[str, Any]:
    """Anthropic shape: ``{"type": "error", "error": {"type", "message", "code"}}``."""
    spec = error.spec
    error_body: dict[str, Any] = {
        "type": spec.anthropic_type,
        "message": error.message,
        "code": spec.code,
    }
    if error.param is not None:
        error_body["param"] = error.param
    body: dict[str, Any] = {"type": "error", "error": _attach_limit(error_body, error)}
    if request_id:
        body["request_id"] = request_id
    return body


def gemini_error_body(error: GatewayError) -> dict[str, Any]:
    """Google shape: ``{"error": {"code": <http>, "message", "status", "details"}}``.

    Google clients read ``error.code`` as the numeric HTTP status, so the
    stable code rides in a ``google.rpc.ErrorInfo`` detail as ``reason``.
    """
    spec = error.spec
    payload: dict[str, Any] = {
        "code": spec.status,
        "message": error.message,
        "status": spec.gemini_status,
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": spec.code,
                "domain": "opengateway",
            }
        ],
    }
    _attach_limit(payload, error)
    return {"error": payload}


def error_body(
    error: GatewayError, dialect: Dialect = "openai", request_id: str | None = None
) -> dict[str, Any]:
    """Dialect-native error body for a non-streaming response."""
    if dialect == "anthropic":
        return anthropic_error_body(error, request_id)
    if dialect == "gemini":
        return gemini_error_body(error)
    return openai_error_body(error)


def responses_error_body(error: GatewayError) -> dict[str, Any]:
    """OpenAI Responses error event payload (``type: "error"``)."""
    spec = error.spec
    payload: dict[str, Any] = {
        "type": "error",
        "code": spec.code,
        "message": error.message,
        "param": error.param,
    }
    _attach_limit(payload, error)
    return payload


def stream_error_frame(error: GatewayError, dialect: Dialect = "openai") -> str:
    """Dialect-native SSE error event for a stream that already started.

    - OpenAI Chat Completions: ``data: {"error": ...}`` then ``data: [DONE]``.
    - OpenAI Responses: ``event: error`` with the Responses error payload.
    - Anthropic Messages: ``event: error`` with the Anthropic error body.
    - Gemini: ``data: {"error": ...}`` with the Google error object.
    """
    if dialect == "anthropic":
        payload = json.dumps(anthropic_error_body(error))
        return f"event: error\ndata: {payload}\n\n"
    if dialect == "responses":
        payload = json.dumps(responses_error_body(error))
        return f"event: error\ndata: {payload}\n\n"
    if dialect == "gemini":
        return f"data: {json.dumps(gemini_error_body(error))}\n\n"
    return f"data: {json.dumps(openai_error_body(error))}\n\ndata: [DONE]\n\n"
