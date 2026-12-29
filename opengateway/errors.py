"""Shared OpenAI-shaped error bodies for both HTTP servers."""

from __future__ import annotations

ERROR_TYPE_FOR_STATUS: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
    500: "internal_error",
    502: "upstream_error",
    503: "configuration_error",
}


def error_envelope(kind: str, message: str) -> dict[str, dict[str, str]]:
    """Return the object both servers send for a failed chat request."""
    return {"error": {"message": message, "type": kind}}


def error_type_for_status(status: int) -> str:
    """Map an HTTP status to the envelope ``type`` field."""
    return ERROR_TYPE_FOR_STATUS.get(status, "internal_error")


class ProviderAdapterMissingError(Exception):
    """A route matched, but that provider's adapter module is not installed."""

    def __init__(self, provider_module: str) -> None:
        self.provider_module = provider_module
        super().__init__(f"provider adapter not installed: {provider_module}")


class ProviderNotConfiguredError(Exception):
    """A route matched, but required provider settings are missing."""

    def __init__(self, provider_module: str, setting: str = "API key") -> None:
        self.provider_module = provider_module
        super().__init__(f"no {setting} configured for provider {provider_module}")
