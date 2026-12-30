"""Python bridge for the Mojo API surface.

The Mojo HTTP server (opengateway.mojo.main) calls into these synchronous
entry points. The non-streaming path owns a one-shot asyncio event loop
that drives the existing async provider code unchanged; the streaming
path spawns a background pump thread per request that feeds SSE frames
into a bounded queue the Mojo reactor drains.

Public surface (called from Mojo via ``Python.import_module``):

- ``handle_chat_completions(body_text, authorization)``: the Mojo
  ``POST /v1/chat/completions`` entry point. Authenticates *before*
  parsing the body (ADR-005 §7), then parses, resolves the model and
  dispatches to the unary or streaming path. Returns
  ``{"status", "body", "headers"}`` for JSON responses or
  ``{"status": 200, "handle": StreamHandle, "headers"}`` for streams.
- ``handle_chat(body, authorization, provider_module)``: envelope wrapper
  around :func:`chat_completion` returning ``{"status", "body",
  "headers"}`` so the Mojo layer never has to catch Python exceptions.
- ``handle_chat_stream(body, authorization, provider_module)``: streaming
  variant returning ``{"status": 200, "handle": StreamHandle, "headers":
  []}`` on success; validation failures return the same error envelope
  shape as ``handle_chat``.
- ``health_check()``: static dict for the ``/health`` route.
- ``authenticate_authorization(authorization)``: root-key validation.
- ``resolve_provider_module(model)``: ``ROUTES_JSON`` then prefix table.
  Empty string means the model is unknown.
- ``render_token_metrics()``: Prometheus text for
  ``opengateway_tokens_total``. The Mojo ``GET /metrics`` handler
  appends it to flare's exposition.

Error envelopes carry ``headers`` as a list of ``[name, value]`` pairs
(retry guidance and ``x-og-error-code``) that the Mojo handler copies
onto the response. See ``opengateway.errors`` for the code table.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from opengateway.catalogue import trust_headers_for_model
from opengateway.errors import (
    GatewayError,
    InvalidJsonError,
    ModelNotFoundError,
    ProviderAdapterMissingError,
    ProviderNotConfiguredError,
    openai_error_body,
    retry_headers,
    to_gateway_error,
)
from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization
from opengateway.mojo_bridge.chat import _validate_request, chat_completion, health_check
from opengateway.mojo_bridge.models import (
    handle_get_model,
    handle_list_models,
    handle_models_request,
)
from opengateway.mojo_bridge.routing import resolve_provider_module
from opengateway.mojo_bridge.stream import start_streaming_chat
from opengateway.mojo_bridge.token_metrics import render_token_metrics

__all__ = [
    "handle_chat_completions",
    "handle_chat",
    "handle_chat_stream",
    "handle_list_models",
    "handle_get_model",
    "handle_models_request",
    "health_check",
    "authenticate_authorization",
    "resolve_provider_module",
    "render_token_metrics",
    "AuthResult",
]

logger = logging.getLogger("opengateway.mojo_bridge")


def handle_chat_completions(
    body_text: str,
    authorization: str | None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
) -> dict[str, Any]:
    """Serve one ``POST /v1/chat/completions`` for the Mojo server.

    Order matches the FastAPI server: authenticate, then parse the body,
    then validate, then resolve the model, then dispatch. A bad key is
    always ``401 invalid_api_key``, whatever the body contains.
    """
    try:
        authenticate_authorization(authorization)
        payload = _parse_json_object(body_text)
        _validate_request(payload)
        model = str(payload["model"])
        provider_module = resolve_provider_module(model)
        if not provider_module:
            from opengateway.catalogue import get_catalogue

            if get_catalogue().find(model) is None:
                raise ModelNotFoundError(f"Unknown model: {model}")
    except Exception as exc:
        return _map_exception(exc)
    # Same truthiness the Mojo handler used before this moved here.
    if str(payload.get("stream")) in ("True", "true"):
        return handle_chat_stream(
            payload,
            authorization,
            provider_module,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
        )
    return handle_chat(
        payload,
        authorization,
        provider_module,
        provider_header=provider_header,
        provider_order_header=provider_order_header,
    )


def _parse_json_object(body_text: str) -> dict[str, Any]:
    if not body_text:
        raise InvalidJsonError("empty request body")
    try:
        payload = json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return payload


def handle_chat(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
) -> dict[str, Any]:
    """Drive a chat completion request synchronously, returning an envelope.

    The envelope shape is ``{"status": <int>, "body": <json str>,
    "headers": [[name, value], ...]}`` so the
    Mojo handler can map ``status`` to an HTTP response code without
    catching Python exceptions itself. Exceptions are classified by
    :func:`opengateway.errors.to_gateway_error`; the body is the OpenAI
    error envelope with a stable ``code`` and ``headers`` carries the
    retry guidance for that code.
    """
    try:
        result = chat_completion(
            body,
            authorization,
            provider_module,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
        )
        headers = [
            [name, value]
            for name, value in trust_headers_for_model(str(body.get("model", ""))).items()
        ]
        return {"status": 200, "body": _json_dumps(result), "headers": headers}
    except Exception as exc:
        return _map_exception(exc)


def handle_chat_stream(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
) -> dict[str, Any]:
    """Validate a streaming request and start the SSE pump thread.

    Returns ``{"status": 200, "handle": StreamHandle, "headers": []}``
    on success; the Mojo handler wraps the handle in a ``ChunkSource``
    and serves it via ``stream_response``. Validation failures return
    the same ``{"status", "body", "headers"}`` envelope shape as
    :func:`handle_chat` so the handler can respond with a plain
    (non-SSE) error.
    """
    try:
        return start_streaming_chat(
            body,
            authorization,
            provider_module,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
        )
    except Exception as exc:
        return _map_exception(exc)


def _map_exception(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ProviderAdapterMissingError):
        logger.warning(
            "provider adapter not installed",
            extra={"provider": exc.provider_module},
        )
    elif isinstance(exc, RuntimeError):
        logger.exception("upstream provider failure")
    elif not isinstance(
        exc, (GatewayError, ProviderNotConfiguredError, PermissionError, ValueError)
    ):
        logger.exception("unhandled error in mojo bridge")
    return error_response(to_gateway_error(exc))


def error_response(error: GatewayError) -> dict[str, Any]:
    """``{"status", "body", "headers"}`` for a coded gateway error."""
    return {
        "status": error.status,
        "body": _json_dumps(openai_error_body(error)),
        "headers": [[name, value] for name, value in retry_headers(error).items()],
    }


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj)
