"""Shared OpenAI-shaped error bodies for both HTTP servers."""

from __future__ import annotations

import json

import httpx

ERROR_TYPE_FOR_STATUS: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
    500: "internal_error",
    502: "upstream_error",
    503: "configuration_error",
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


def error_type_for_status(status: int) -> str:
    """Map an HTTP status to the envelope ``type`` field."""
    return ERROR_TYPE_FOR_STATUS.get(status, "internal_error")


class ProviderAdapterMissingError(Exception):
    """A route matched, but that provider's adapter module is not installed."""

    def __init__(self, provider_module: str) -> None:
        self.provider_module = provider_module
        super().__init__(f"provider adapter not installed: {provider_module}")


class ProviderNotConfiguredError(Exception):
    """A route matched, but that provider has no API key configured."""

    def __init__(self, provider_module: str) -> None:
        self.provider_module = provider_module
        super().__init__(f"no API key configured for provider {provider_module}")
