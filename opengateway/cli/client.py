"""HTTP client, URL safety checks and stable error/exit-code mapping."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_FORBIDDEN = 4
EXIT_NOT_FOUND = 5
EXIT_CONFLICT = 6
EXIT_INVALID = 7
EXIT_GATEWAY = 8
EXIT_NETWORK = 9

EXIT_CODES: dict[str, dict[str, Any]] = {
    "ok": {"code": EXIT_OK, "meaning": "Success."},
    "error": {"code": EXIT_ERROR, "meaning": "Unexpected local error."},
    "usage": {"code": EXIT_USAGE, "meaning": "Invalid CLI arguments or local validation."},
    "auth": {"code": EXIT_AUTH, "meaning": "Missing, invalid or expired credential (401)."},
    "forbidden": {"code": EXIT_FORBIDDEN, "meaning": "Permission denied / session required (403)."},
    "not_found": {"code": EXIT_NOT_FOUND, "meaning": "Resource or route not found (404)."},
    "conflict": {
        "code": EXIT_CONFLICT,
        "meaning": "Conflict or review required (409; inspect error.review/digest then retry with --ack).",
    },
    "invalid": {
        "code": EXIT_INVALID,
        "meaning": "Invalid request rejected by the gateway (400/422).",
    },
    "gateway": {"code": EXIT_GATEWAY, "meaning": "Gateway/upstream server failure (5xx)."},
    "network": {
        "code": EXIT_NETWORK,
        "meaning": "Could not connect to the gateway or TLS failure.",
    },
}


class CliError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "error",
        exit_code: int = EXIT_ERROR,
        status: int | None = None,
        details: Any = None,
        review: Any = None,
        digest: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.status = status
        self.details = details
        self.review = review
        self.digest = digest
        self.retryable = retryable


class UsageError(CliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="usage_error", exit_code=EXIT_USAGE)


def validate_base_url(url: str) -> str:
    """Require HTTPS, except plain HTTP on loopback hosts."""
    raw = url.strip()
    if not raw:
        raise UsageError("base URL is required (use --url or OG_URL)")
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise UsageError("base URL must be http(s)://host[:port]")
    if parts.username or parts.password:
        raise UsageError("base URL must not include credentials")
    if parts.query or parts.fragment:
        raise UsageError("base URL must not include a query string or fragment")
    host = parts.hostname.lower()
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not loopback:
        raise UsageError("HTTPS is required except for loopback hosts")
    path = parts.path.rstrip("/")
    if path:
        # Allow a path prefix for gateways mounted behind a reverse proxy.
        pass
    port = f":{parts.port}" if parts.port else ""
    stated = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{parts.scheme}://{stated}{port}{path}"


def _exit_for_status(status: int, code: str) -> int:
    if code == "review_required" or code == "setting_pinned" or status == 409:
        return EXIT_CONFLICT
    if status == 401 or code in {"invalid_api_key"}:
        return EXIT_AUTH
    if status == 403 or code in {
        "permission_denied",
        "session_required",
        "key_disabled",
        "key_expired",
    }:
        return EXIT_FORBIDDEN
    if status == 404 or code in {"not_found", "model_not_found"}:
        return EXIT_NOT_FOUND
    if status in {400, 422} or code in {
        "invalid_request",
        "invalid_json",
        "unsupported",
        "provider_not_served",
        "invalid_strategy",
    }:
        return EXIT_INVALID
    if status >= 500:
        return EXIT_GATEWAY
    return EXIT_ERROR


@dataclass
class ApiResult:
    status: int
    data: Any
    headers: dict[str, str]
    text: str


class ApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        session_header: str | None = None,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        parts = urlsplit(self.base_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        self._base_path = parts.path.rstrip("/")
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "og-cli/1",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif session_header:
            headers["X-OG-Session"] = session_header
        kwargs: dict[str, Any] = {
            "base_url": origin,
            "headers": headers,
            "timeout": timeout,
            "follow_redirects": False,
        }
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.Client(**kwargs)

    def close(self) -> None:
        self._client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        anonymous: bool = False,
        expect_text: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> ApiResult:
        if not path.startswith("/"):
            raise UsageError("API path must be an absolute in-gateway path starting with /")
        if path.startswith("//"):
            raise UsageError("API path must not be a protocol-relative URL")
        headers = dict(extra_headers or {})
        if anonymous:
            headers["Authorization"] = ""
        params = None
        if query:
            params = {
                str(key): (str(value).lower() if isinstance(value, bool) else str(value))
                for key, value in query.items()
                if value is not None
            }
        request_path = f"{self._base_path}{path}" if self._base_path else path
        try:
            response = self._client.request(
                method=method.upper(),
                url=request_path,
                params=params,
                json=body if body is not None and method.upper() != "GET" else None,
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise CliError(
                f"request timed out: {exc}",
                code="network_timeout",
                exit_code=EXIT_NETWORK,
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise CliError(
                f"could not reach gateway: {exc}",
                code="network_error",
                exit_code=EXIT_NETWORK,
                retryable=True,
            ) from exc
        result_headers = {key.lower(): value for key, value in response.headers.items()}
        text = response.text
        if response.status_code >= 400:
            self._raise_http_error(response, text, result_headers)
        if expect_text:
            return ApiResult(
                status=response.status_code,
                data=text,
                headers=result_headers,
                text=text,
            )
        if not text.strip():
            data: Any = {}
        else:
            try:
                data = response.json()
            except json.JSONDecodeError:
                data = text
        return ApiResult(
            status=response.status_code,
            data=data,
            headers=result_headers,
            text=text,
        )

    @staticmethod
    def _raise_http_error(
        response: httpx.Response,
        text: str,
        headers: dict[str, str],
    ) -> None:
        status = response.status_code
        code = headers.get("x-og-error-code") or ""
        message = text[:500] if text else f"HTTP {status}"
        details: Any = None
        review: Any = None
        digest: str | None = headers.get("x-og-review-digest")
        retryable = headers.get("x-should-retry") == "true"
        try:
            payload = response.json()
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            details = payload
            error = payload.get("error")
            if isinstance(error, dict):
                if isinstance(error.get("code"), str):
                    code = error["code"]
                if isinstance(error.get("message"), str):
                    message = error["message"]
                if error.get("param") is not None:
                    details = {"param": error.get("param"), "body": payload}
                if error.get("review") is not None:
                    review = error.get("review")
                if isinstance(error.get("digest"), str):
                    digest = error["digest"]
            if payload.get("review") is not None:
                review = payload.get("review")
            if isinstance(payload.get("digest"), str):
                digest = payload["digest"]
        if not code:
            code = (
                "invalid_request"
                if status in {400, 422}
                else (
                    "invalid_api_key"
                    if status == 401
                    else "permission_denied"
                    if status == 403
                    else "not_found"
                    if status == 404
                    else "review_required"
                    if status == 409
                    else "internal_error"
                )
            )
        raise CliError(
            str(message),
            code=str(code),
            exit_code=_exit_for_status(status, str(code)),
            status=status,
            details=details,
            review=review,
            digest=digest,
            retryable=retryable,
        )
