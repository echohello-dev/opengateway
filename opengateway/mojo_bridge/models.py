"""``GET /v1/models`` and single-model lookup entry points for both servers.

The Mojo HTTP handler and the FastAPI dev server both call these functions
so auth, availability filtering and response shapes stay identical. No
upstream provider is ever contacted.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from opengateway.errors import (
    GatewayError,
    InvalidApiKeyError,
    ModelNotFoundError,
    gemini_error_body,
    openai_error_body,
    retry_headers,
    to_gateway_error,
)
from opengateway.model_discovery import (
    get_model_payload,
    get_model_row,
    list_model_rows,
    list_models_payload,
)
from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization


def _authenticate_discovery(
    authorization: str | None, x_goog_api_key: str | None
) -> tuple[AuthResult, bool]:
    """Authenticate discovery using Gemini or Bearer credentials."""
    if x_goog_api_key:
        if authorization and authorization.strip():
            raise InvalidApiKeyError("send x-goog-api-key only; Authorization is not allowed")
        result = authenticate_authorization(f"Bearer {x_goog_api_key.strip()}")
        return result, True
    if not authorization:
        raise InvalidApiKeyError("missing or malformed authorization header")
    result = authenticate_authorization(authorization)
    return result, False


def _error_envelope(error: GatewayError, *, gemini: bool = False) -> dict[str, Any]:
    body = gemini_error_body(error) if gemini else openai_error_body(error)
    return {
        "status": error.status,
        "body": json.dumps(body),
        "headers": [[name, value] for name, value in retry_headers(error).items()],
    }


def _map_exception(exc: Exception, *, gemini: bool = False) -> dict[str, Any]:
    return _error_envelope(to_gateway_error(exc), gemini=gemini)


def _success(body: dict[str, Any]) -> dict[str, Any]:
    return {"status": 200, "body": json.dumps(body), "headers": []}


def handle_list_models(
    authorization: str | None,
    x_goog_api_key: str | None = None,
    *,
    include_unavailable: bool = False,
) -> dict[str, Any]:
    try:
        auth, gemini_shape = _authenticate_discovery(authorization, x_goog_api_key)
        rows = list_model_rows(
            key_models=auth.models,
            include_unavailable=include_unavailable,
            workspace_id=auth.workspace_id,
        )
        return _success(list_models_payload(rows, gemini_shape=gemini_shape))
    except Exception as exc:
        return _map_exception(exc, gemini=bool(x_goog_api_key))


def handle_get_model(
    model_id: str,
    authorization: str | None,
    x_goog_api_key: str | None = None,
) -> dict[str, Any]:
    try:
        auth, gemini_shape = _authenticate_discovery(authorization, x_goog_api_key)
        if not model_id:
            raise ModelNotFoundError("Unknown model: ")
        row = get_model_row(model_id, key_models=auth.models, workspace_id=auth.workspace_id)
        return _success(get_model_payload(row, gemini_shape=gemini_shape))
    except Exception as exc:
        return _map_exception(exc, gemini=bool(x_goog_api_key))


def handle_limits(authorization: str | None) -> dict[str, Any]:
    """``GET /v1/limits`` returning applicable budgets and rate limits."""
    try:
        if not authorization:
            raise InvalidApiKeyError("missing or malformed authorization header")
        auth = authenticate_authorization(authorization)
        from opengateway.budgets import LimitContext, limits_for_key

        return _success(limits_for_key(LimitContext.from_auth(auth)))
    except Exception as exc:
        return _map_exception(exc)


def handle_models_request(
    url: str,
    authorization: str | None,
    x_goog_api_key: str | None = None,
) -> dict[str, Any]:
    """Route ``GET /v1/models`` and ``/v1/models/<id>`` from the Mojo URL."""
    parts = urlsplit(url)
    path = unquote(parts.path)
    if path in ("/v1/models", "/v1/models/"):
        query = parse_qs(parts.query)
        include = any(
            value.lower() in {"1", "true", "yes"} for value in query.get("include_unavailable", [])
        )
        return handle_list_models(authorization, x_goog_api_key, include_unavailable=include)
    prefix = "/v1/models/"
    if path.startswith(prefix):
        model_id = path[len(prefix) :]
        if model_id.endswith("/"):
            model_id = model_id[:-1]
        return handle_get_model(model_id, authorization, x_goog_api_key)
    return _error_envelope(GatewayError("Not Found", code="not_found"))
