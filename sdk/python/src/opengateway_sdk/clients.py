"""Provider and gateway HTTP clients."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx

from .dialects import build_payload, iter_sse, parse_completion, parse_stream_events
from .errors import GatewayError, parse_gateway_error
from .types import Capabilities, Completion, GatewayMetadata, Request, StreamEvent

OPENAI_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=True,
    images=True,
    files=False,
    web_search=False,
)
ANTHROPIC_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=True,
    images=True,
    files=True,
    web_search=False,
)
GOOGLE_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=True,
    images=True,
    files=True,
    web_search=True,
)
OPENAI_COMPATIBLE_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=False,
    images=False,
    files=False,
    web_search=False,
)
LOCAL_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=False,
    images=False,
    files=False,
    web_search=False,
)
GATEWAY_CAPABILITIES = Capabilities(
    streaming=True,
    tools=True,
    structured_output=True,
    reasoning=True,
    images=True,
    files=True,
    web_search=True,
)


def _merge_headers(*parts: dict[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    lower_to_key: dict[str, str] = {}
    for part in parts:
        for key, value in (part or {}).items():
            lower = key.lower()
            if lower in lower_to_key and lower_to_key[lower] != key:
                merged.pop(lower_to_key[lower], None)
            merged[key] = value
            lower_to_key[lower] = key
    return merged


def _gateway_url(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        base = base[:-3]
    return base + path


def _api_url(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        base = base[:-3]
    return base + path


class ProviderClient:
    """Base provider client. Subclasses define endpoints, auth and dialects."""

    provider: str = "base"
    dialects: frozenset[str] = frozenset({"openai"})
    requires_key: bool = True
    default_capabilities: Capabilities = OPENAI_CAPABILITIES

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30.0,
        http_client: httpx.Client | None = None,
        capabilities: Capabilities | dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = dict(headers or {})
        self.timeout_s = timeout_s
        self.capabilities = self.default_capabilities.merge(capabilities)
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout_s)

    def capabilities_for(self, dialect: str) -> Capabilities:
        if dialect not in self.dialects:
            return Capabilities(
                streaming=False,
                tools=False,
                structured_output=False,
                reasoning=False,
                images=False,
                files=False,
                web_search=False,
            )
        return self.capabilities

    def _auth_headers(self, dialect: str) -> dict[str, str]:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    def build_http_request(
        self,
        dialect: str,
        request: Request,
        model: str,
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        raise NotImplementedError

    def request(self, dialect: str, request: Request, model: str) -> Completion:
        if dialect not in self.dialects:
            raise GatewayError(
                f"provider {self.provider} does not support dialect {dialect}",
                status=422,
                code="unsupported",
                retryable=False,
                dialect=dialect,
                provider=self.provider,
            )
        url, headers, payload = self.build_http_request(dialect, request, model, stream=False)
        try:
            response = self._http.request("POST", url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise GatewayError(
                str(exc) or "provider timeout",
                status=504,
                code="provider_timeout",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
            ) from exc
        except httpx.RequestError as exc:
            raise GatewayError(
                str(exc) or "provider unavailable",
                status=503,
                code="provider_unavailable",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
            ) from exc
        response_headers = {str(k): str(v) for k, v in response.headers.items()}
        if response.status_code >= 400:
            raise parse_gateway_error(
                response.status_code,
                response.text,
                response_headers,
                dialect=dialect,
                provider_hint=self.provider,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise GatewayError(
                "provider returned invalid JSON",
                status=502,
                code="invalid_upstream_response",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
                headers=response_headers,
            ) from exc
        if not isinstance(data, dict):
            raise GatewayError(
                "provider returned a non-object response",
                status=502,
                code="invalid_upstream_response",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
                headers=response_headers,
            )
        return parse_completion(dialect, model, data, headers=response_headers)

    def stream(self, dialect: str, request: Request, model: str) -> Iterator[StreamEvent]:
        if dialect not in self.dialects:
            raise GatewayError(
                f"provider {self.provider} does not support dialect {dialect}",
                status=422,
                code="unsupported",
                retryable=False,
                dialect=dialect,
                provider=self.provider,
            )
        url, headers, payload = self.build_http_request(dialect, request, model, stream=True)
        try:
            with self._http.stream("POST", url, headers=headers, json=payload) as response:
                response_headers = {str(k): str(v) for k, v in response.headers.items()}
                if response.status_code >= 400:
                    response.read()
                    raise parse_gateway_error(
                        response.status_code,
                        response.text,
                        response_headers,
                        dialect=dialect,
                        provider_hint=self.provider,
                    )
                sse = iter_sse(response.iter_lines())
                yield from parse_stream_events(
                    dialect, sse, gateway=GatewayMetadata.from_headers(response_headers)
                )
        except httpx.TimeoutException as exc:
            raise GatewayError(
                str(exc) or "provider timeout",
                status=504,
                code="provider_timeout",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
            ) from exc
        except httpx.RequestError as exc:
            raise GatewayError(
                str(exc) or "provider unavailable",
                status=503,
                code="provider_unavailable",
                retryable=True,
                dialect=dialect,
                provider=self.provider,
            ) from exc

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> ProviderClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class GatewayClient(ProviderClient):
    """Talks to an OpenGateway deployment using a gateway API key only."""

    provider = "gateway"
    dialects = frozenset({"openai", "responses", "anthropic", "gemini"})
    requires_key = True
    default_capabilities = GATEWAY_CAPABILITIES

    def __init__(self, *, base_url: str, gateway_api_key: str, **kwargs: Any) -> None:
        if not gateway_api_key:
            raise ValueError("gateway_api_key is required in gateway mode")
        super().__init__(base_url=base_url, api_key=gateway_api_key, **kwargs)

    def _auth_headers(self, dialect: str) -> dict[str, str]:
        if dialect in {"openai", "responses"}:
            return {"Authorization": f"Bearer {self.api_key}"}
        if dialect == "anthropic":
            return {
                "x-api-key": str(self.api_key),
                "anthropic-version": "2023-06-01",
            }
        if dialect == "gemini":
            return {"x-goog-api-key": str(self.api_key)}
        return {}

    def build_http_request(
        self, dialect: str, request: Request, model: str, *, stream: bool
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        payload = build_payload(dialect, model, request, stream=stream)
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers(dialect),
            self.headers,
            request.headers,
        )
        if dialect == "openai":
            url = _gateway_url(self.base_url, "/v1/chat/completions")
        elif dialect == "responses":
            url = _gateway_url(self.base_url, "/v1/responses")
        elif dialect == "anthropic":
            url = _gateway_url(self.base_url, "/v1/messages")
        elif dialect == "gemini":
            safe_model = quote(model, safe="/-._~")
            if stream:
                url = _gateway_url(
                    self.base_url,
                    f"/v1/models/{safe_model}:streamGenerateContent?alt=sse",
                )
            else:
                url = _gateway_url(self.base_url, f"/v1/models/{safe_model}:generateContent")
        else:
            raise ValueError(f"unsupported dialect: {dialect}")
        return url, headers, payload

    def list_models(
        self, *, dialect: str | None = None, include_unavailable: bool = False
    ) -> tuple[dict[str, Any], dict[str, str]]:
        auth_dialect = dialect or "openai"
        params = {"include_unavailable": "true"} if include_unavailable else None
        url = _gateway_url(self.base_url, "/v1/models")
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers(auth_dialect),
            self.headers,
        )
        try:
            response = self._http.request("GET", url, headers=headers, params=params)
        except httpx.RequestError as exc:
            raise GatewayError(
                str(exc) or "gateway unavailable",
                status=503,
                code="provider_unavailable",
                retryable=True,
                dialect=auth_dialect,
            ) from exc
        response_headers = {str(k): str(v) for k, v in response.headers.items()}
        if response.status_code >= 400:
            raise parse_gateway_error(
                response.status_code,
                response.text,
                response_headers,
                dialect=auth_dialect,
            )
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}, response_headers

    def get_model(
        self, model_id: str, *, dialect: str | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        auth_dialect = dialect or "openai"
        safe_id = quote(model_id, safe="/-._~")
        url = _gateway_url(self.base_url, f"/v1/models/{safe_id}")
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers(auth_dialect),
            self.headers,
        )
        try:
            response = self._http.request("GET", url, headers=headers)
        except httpx.RequestError as exc:
            raise GatewayError(
                str(exc) or "gateway unavailable",
                status=503,
                code="provider_unavailable",
                retryable=True,
                dialect=auth_dialect,
            ) from exc
        response_headers = {str(k): str(v) for k, v in response.headers.items()}
        if response.status_code >= 400:
            raise parse_gateway_error(
                response.status_code,
                response.text,
                response_headers,
                dialect=auth_dialect,
            )
        data = response.json()
        return data if isinstance(data, dict) else {}, response_headers

    def limits(self) -> tuple[dict[str, Any], dict[str, str]]:
        url = _gateway_url(self.base_url, "/v1/limits")
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers("openai"),
            self.headers,
        )
        try:
            response = self._http.request("GET", url, headers=headers)
        except httpx.RequestError as exc:
            raise GatewayError(
                str(exc) or "gateway unavailable",
                status=503,
                code="provider_unavailable",
                retryable=True,
                dialect="openai",
            ) from exc
        response_headers = {str(k): str(v) for k, v in response.headers.items()}
        if response.status_code >= 400:
            raise parse_gateway_error(
                response.status_code,
                response.text,
                response_headers,
                dialect="openai",
            )
        data = response.json()
        return data if isinstance(data, dict) else {}, response_headers


class OpenAIClient(ProviderClient):
    provider = "openai"
    dialects = frozenset({"openai", "responses"})
    default_capabilities = OPENAI_CAPABILITIES

    def __init__(self, *, base_url: str = "https://api.openai.com/v1", **kwargs: Any) -> None:
        super().__init__(base_url=base_url, **kwargs)

    def build_http_request(
        self, dialect: str, request: Request, model: str, *, stream: bool
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        payload = build_payload(dialect, model, request, stream=stream)
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers(dialect),
            self.headers,
            request.headers,
        )
        base = self.base_url.rstrip("/")
        if dialect == "openai":
            url = f"{base}/chat/completions"
        elif dialect == "responses":
            url = f"{base}/responses"
        else:
            raise ValueError(f"OpenAI client does not support dialect {dialect}")
        return url, headers, payload


class AnthropicClient(ProviderClient):
    provider = "anthropic"
    dialects = frozenset({"anthropic"})
    default_capabilities = ANTHROPIC_CAPABILITIES

    def __init__(self, *, base_url: str = "https://api.anthropic.com", **kwargs: Any) -> None:
        super().__init__(base_url=base_url, **kwargs)

    def _auth_headers(self, dialect: str) -> dict[str, str]:
        headers = {"anthropic-version": "2023-06-01"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def build_http_request(
        self, dialect: str, request: Request, model: str, *, stream: bool
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        payload = build_payload("anthropic", model, request, stream=stream)
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers("anthropic"),
            self.headers,
            request.headers,
        )
        url = _api_url(self.base_url, "/v1/messages")
        return url, headers, payload


class GoogleClient(ProviderClient):
    provider = "google"
    dialects = frozenset({"gemini"})
    default_capabilities = GOOGLE_CAPABILITIES

    def __init__(
        self,
        *,
        base_url: str = "https://generativelanguage.googleapis.com",
        **kwargs: Any,
    ) -> None:
        super().__init__(base_url=base_url, **kwargs)

    def _auth_headers(self, dialect: str) -> dict[str, str]:
        if self.api_key:
            return {"x-goog-api-key": self.api_key}
        return {}

    def build_http_request(
        self, dialect: str, request: Request, model: str, *, stream: bool
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        payload = build_payload("gemini", model, request, stream=False)
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers("gemini"),
            self.headers,
            request.headers,
        )
        base = self.base_url.rstrip("/")
        safe_model = quote(model, safe="-._~")
        if stream:
            url = f"{base}/v1beta/models/{safe_model}:streamGenerateContent?alt=sse"
        else:
            url = f"{base}/v1beta/models/{safe_model}:generateContent"
        return url, headers, payload


class OpenAICompatibleClient(ProviderClient):
    provider = "openai-compatible"
    dialects = frozenset({"openai"})
    requires_key = False
    default_capabilities = OPENAI_COMPATIBLE_CAPABILITIES

    def __init__(
        self,
        *,
        base_url: str,
        dialects: set[str] | frozenset[str] | None = None,
        provider_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required for an OpenAI-compatible client")
        if provider_name:
            self.provider = provider_name
        if dialects:
            self.dialects = frozenset(dialects) & {"openai", "responses"}
        super().__init__(base_url=base_url, **kwargs)

    def build_http_request(
        self, dialect: str, request: Request, model: str, *, stream: bool
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        payload = build_payload(dialect, model, request, stream=stream)
        headers = _merge_headers(
            {"Content-Type": "application/json"},
            self._auth_headers(dialect),
            self.headers,
            request.headers,
        )
        base = self.base_url.rstrip("/")
        if dialect == "openai":
            url = f"{base}/chat/completions"
        elif dialect == "responses":
            url = f"{base}/responses"
        else:
            raise ValueError(f"compatible client does not support dialect {dialect}")
        return url, headers, payload


class LocalClient(OpenAICompatibleClient):
    provider = "local"
    default_capabilities = LOCAL_CAPABILITIES

    def __init__(self, *, base_url: str, **kwargs: Any) -> None:
        kwargs.setdefault("dialects", {"openai"})
        kwargs.setdefault("provider_name", "local")
        super().__init__(base_url=base_url, **kwargs)
