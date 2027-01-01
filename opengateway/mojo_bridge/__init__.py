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
- ``handle_chat_completions_mojo(...)``: Mojo transport wrapper that
  decodes flare's byte-preserving ``Request.text()`` string back to raw
  UTF-8 bytes before calling :func:`handle_chat_completions`.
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
import time
from typing import Any

from opengateway.errors import (
    GatewayError,
    InvalidApiKeyError,
    ModelNotFoundError,
    ProviderAdapterMissingError,
    ProviderNotConfiguredError,
    UpstreamError,
    error_envelope,
    openai_error_body,
    retry_headers,
    to_gateway_error,
    upstream_envelope,
    upstream_error_code,
)
from opengateway.fidelity import parse_fidelity_policy
from opengateway.log_setup import configure_logging
from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization
from opengateway.mojo_bridge.chat import (
    _validate_request,
    chat_completion_with_headers,
    health_check,
)
from opengateway.mojo_bridge.models import (
    handle_get_model,
    handle_limits,
    handle_list_models,
    handle_models_request,
)
from opengateway.mojo_bridge.routing import resolve_provider_module, resolve_route
from opengateway.mojo_bridge.stream import start_streaming_chat
from opengateway.mojo_bridge.token_metrics import render_token_metrics
from opengateway.request_log import log_chat_outcome
from opengateway.traces import TraceContext, new_trace, provider_name

__all__ = [
    "handle_chat_completions",
    "handle_chat_completions_mojo",
    "handle_chat",
    "handle_chat_stream",
    "handle_list_models",
    "handle_get_model",
    "handle_limits",
    "handle_models_request",
    "handle_responses_request",
    "handle_responses",
    "handle_responses_not_found",
    "handle_messages_request",
    "handle_messages",
    "handle_messages_count_tokens",
    "handle_gemini_request",
    "handle_gemini",
    "handle_gemini_files_request",
    "handle_http_request",
    "handle_http_request_mojo",
    "handle_dashboard_request",
    "handle_dashboard_request_mojo",
    "DialectStreamHandle",
    "health_check",
    "authenticate_authorization",
    "check_authorization",
    "validate_startup_config",
    "resolve_provider_module",
    "render_token_metrics",
    "AuthResult",
]

logger = logging.getLogger("opengateway.mojo_bridge")


def _mojo_raw_bytes(body_text: str | bytes | None) -> bytes:
    """Recover raw HTTP bytes from Mojo's ``Request.text()`` string.

    flare decodes each body byte to the Unicode codepoint with the same
    numeric value (0..255), so a Python ``str`` received across the Mojo
    boundary round-trips to the original bytes via latin-1. JSON/UTF-8
    bodies are then decoded normally, and binary uploads stay byte-exact.
    """
    if body_text is None:
        return b""
    if isinstance(body_text, bytes):
        return body_text
    if not body_text:
        return b""
    try:
        return body_text.encode("latin-1")
    except UnicodeEncodeError:
        return body_text.encode("utf-8")


def validate_startup_config() -> None:
    """Startup guard called by the Mojo server before binding a listener."""
    from opengateway.config import validate_startup_security

    validate_startup_security()


def _headers_from_mojo(
    request_id: str | None,
    trace_header: str | None,
    trace_text_header: str | None,
    session_header: str | None,
    project_header: str | None,
    tags_header: str | None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in (
        ("x-request-id", request_id),
        ("x-og-trace", trace_header),
        ("x-og-trace-text", trace_text_header),
        ("x-og-session-id", session_header),
        ("x-og-project", project_header),
        ("x-og-tags", tags_header),
    ):
        if value:
            headers[name] = value
    return headers


def check_authorization(authorization: str | None) -> dict[str, Any]:
    """Authenticate a chat request before its body is read.

    Returns ``{"status": 200, "body": ""}`` when the caller is admitted,
    otherwise the legacy error envelope. A rejection writes the chat log
    line with no model and ``stream`` false, matching the FastAPI server.
    """
    configure_logging()
    started = time.perf_counter()
    try:
        authenticate_authorization(authorization)
    except Exception as exc:
        envelope = _authorization_error_envelope(exc)
        log_chat_outcome(
            key_id="",
            model="",
            status=int(envelope["status"]),
            started=started,
            stream=False,
        )
        return envelope
    return {"status": 200, "body": ""}


def _authorization_error_envelope(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, (InvalidApiKeyError, PermissionError)):
        return {
            "status": 401,
            "body": _json_dumps(error_envelope("authentication_error", str(exc))),
        }
    if isinstance(exc, ValueError):
        return {
            "status": 400,
            "body": _json_dumps(error_envelope("invalid_request_error", str(exc))),
        }
    if isinstance(exc, ProviderAdapterMissingError):
        return {
            "status": 503,
            "body": _json_dumps(error_envelope("configuration_error", str(exc))),
        }
    if isinstance(exc, ProviderNotConfiguredError):
        return {
            "status": 503,
            "body": _json_dumps(error_envelope("configuration_error", str(exc))),
        }
    if isinstance(exc, RuntimeError):
        return {
            "status": 502,
            "body": _json_dumps(upstream_envelope(upstream_error_code(exc))),
        }
    return {
        "status": 500,
        "body": _json_dumps(error_envelope("internal_error", "internal error")),
    }


def handle_chat_completions(
    body_text: str | bytes,
    authorization: str | None,
    fidelity_header: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    max_attempts_header: str | None = None,
    content_type: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Serve one ``POST /v1/chat/completions`` for the Mojo server.

    Order matches the FastAPI server: authenticate, then parse the body,
    then validate, then resolve the model, then dispatch. A bad key is
    always ``401 invalid_api_key``, whatever the body contains.
    """
    configure_logging()
    try:
        auth = authenticate_authorization(authorization)
    except Exception as exc:
        return _map_exception(exc)

    import time

    headers = _headers_from_mojo(
        request_id,
        trace_header,
        trace_text_header,
        session_header,
        project_header,
        tags_header,
    )
    trace = new_trace(
        request_id=request_id or f"req-{time.perf_counter_ns()}",
        headers=headers,
        key_id=auth.key_id,
        authorization=authorization,
        workspace=auth.workspace_id,
    )
    try:
        payload = _parse_json_object(
            body_text, content_type=content_type, content_encoding=content_encoding
        )
        trace.take_request(payload)
        _validate_request(payload)
        parse_fidelity_policy(fidelity_header)
        model = str(payload["model"])
        provider_module = resolve_provider_module(model)
        if not provider_module:
            from opengateway.catalogue import get_catalogue
            from opengateway.routers import lookup_router

            if get_catalogue().find(model) is None and lookup_router(model) is None:
                raise ModelNotFoundError(f"Unknown model: {model}")
    except Exception as exc:
        trace.finish_error(exc)
        trace.submit()
        return _map_exception(exc)
    # Same truthiness the Mojo handler used before this moved here.
    if str(payload.get("stream")) in ("True", "true"):
        return handle_chat_stream(
            payload,
            authorization,
            provider_module,
            fidelity_header,
            provider_header,
            provider_order_header,
            _trace=trace,
            max_attempts_header=max_attempts_header,
        )
    return handle_chat(
        payload,
        authorization,
        provider_module,
        fidelity_header,
        provider_header,
        provider_order_header,
        _trace=trace,
        max_attempts_header=max_attempts_header,
    )


def handle_chat_completions_mojo(
    body_text: str,
    authorization: str | None,
    fidelity_header: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    max_attempts_header: str | None = None,
    content_type: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Mojo-interop wrapper around :func:`handle_chat_completions`.

    Accepts the latin-1-preserving string produced by flare's
    ``Request.text()`` and converts it to raw bytes before the shared
    parser runs, avoiding mojibake for non-ASCII UTF-8 JSON bodies.
    """
    return handle_chat_completions(
        _mojo_raw_bytes(body_text),
        authorization,
        fidelity_header,
        request_id,
        trace_header,
        trace_text_header,
        session_header,
        project_header,
        tags_header,
        provider_header,
        provider_order_header,
        max_attempts_header,
        content_type,
        content_encoding,
    )


def _parse_json_object(
    body_text: str | bytes,
    *,
    content_type: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    from opengateway.request_validation import decode_json_bytes, parse_json_text

    if isinstance(body_text, bytes):
        return decode_json_bytes(
            body_text,
            content_type=content_type,
            content_encoding=content_encoding,
        )
    return parse_json_text(body_text)


def handle_chat(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    _trace: TraceContext | None = None,
    max_attempts_header: str | None = None,
) -> dict[str, Any]:
    """Drive a chat completion request synchronously, returning an envelope.

    The envelope shape is ``{"status": <int>, "body": <json str>,
    "headers": [[name, value], ...]}`` so the
    Mojo handler can map ``status`` to an HTTP response code without
    catching Python exceptions itself. Exceptions are classified by
    :func:`opengateway.errors.to_gateway_error`; the body is the OpenAI
    error envelope with a stable ``code`` and ``headers`` carries the
    retry guidance for that code. Successful responses also carry
    ``x-og-degradation`` when best_effort changed the request.
    """
    configure_logging()
    started = time.perf_counter()
    trace = _trace
    try:
        if trace is None:
            auth = authenticate_authorization(authorization)
            trace = new_trace(
                request_id=f"req-{time.perf_counter_ns()}",
                headers={},
                key_id=auth.key_id,
                authorization=authorization,
                workspace=auth.workspace_id,
            )
        trace.take_request(body)
        result, headers = chat_completion_with_headers(
            body,
            authorization,
            provider_module,
            fidelity_header,
            provider_header,
            provider_order_header,
            _trace=trace,
            max_attempts_header=max_attempts_header,
        )
        _log_bridge_attempt(
            body,
            authorization,
            200,
            started,
            stream=False,
            usage=_usage_mapping(result),
        )
        return {"status": 200, "body": _json_dumps(result), "headers": headers}
    except Exception as exc:
        if trace is not None:
            trace.finish_error(
                exc,
                primary_provider=provider_name(provider_module),
            )
            trace.submit()
        envelope = _map_exception(exc)
        _log_bridge_attempt(
            body,
            authorization,
            int(envelope["status"]),
            started,
            stream=False,
            usage=None,
        )
        return envelope


def handle_chat_stream(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    _trace: TraceContext | None = None,
    max_attempts_header: str | None = None,
) -> dict[str, Any]:
    """Validate a streaming request and start the SSE pump thread.

    Returns ``{"status": 200, "handle": StreamHandle, "headers": [...]}``
    on success; the Mojo handler wraps the handle in a ``ChunkSource``
    and serves it via ``stream_response``. Validation failures return
    the same ``{"status", "body", "headers"}`` envelope shape as
    :func:`handle_chat` so the handler can respond with a plain
    (non-SSE) error. Successful streams carry ``x-og-degradation`` when
    best_effort changed the request.
    """
    configure_logging()
    started = time.perf_counter()
    try:
        return start_streaming_chat(
            body,
            authorization,
            provider_module,
            fidelity_header,
            provider_header,
            provider_order_header,
            _trace=_trace,
            max_attempts_header=max_attempts_header,
            started=started,
        )
    except Exception as exc:
        if _trace is not None:
            _trace.finish_error(exc)
            _trace.submit()
        envelope = _map_exception(exc)
        _log_bridge_attempt(
            body,
            authorization,
            int(envelope["status"]),
            started,
            stream=True,
            usage=None,
        )
        return envelope


def _log_bridge_attempt(
    body: dict[str, Any],
    authorization: str | None,
    status: int,
    started: float,
    *,
    stream: bool,
    usage: dict[str, Any] | None,
) -> None:
    """Log one Mojo-bridge attempt. Auth is best-effort and never raises."""
    model = body.get("model")
    model_name = model if isinstance(model, str) else ""
    route = None
    if model_name and usage is not None:
        route, _module = resolve_route(model_name)
    log_chat_outcome(
        key_id=_key_id_for_log(authorization),
        model=model_name,
        status=status,
        started=started,
        stream=stream,
        usage=usage,
        route=route,
    )


def _key_id_for_log(authorization: str | None) -> str:
    try:
        return authenticate_authorization(authorization).key_id
    except Exception:
        return ""


def _usage_mapping(result: dict[str, Any]) -> dict[str, Any] | None:
    usage = result.get("usage")
    if isinstance(usage, dict):
        return usage
    return None


def handle_dashboard_request(
    method: str,
    url: str,
    body: str | bytes | None = None,
    authorization: str | None = None,
    x_og_session: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    accept: str | None = None,
    x_og_ingest_token: str | None = None,
    x_goog_api_key: str | None = None,
    host: str | None = None,
    x_forwarded_proto: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Serve dashboard assets, control plane, SCIM and docs from Mojo."""
    from opengateway.dashboard.routes import handle_dashboard_request as _handle

    return _handle(
        method,
        url,
        body,
        authorization,
        x_og_session,
        content_type,
        request_id,
        accept,
        x_og_ingest_token,
        x_goog_api_key,
        host,
        x_forwarded_proto,
        content_encoding,
    )


def handle_dashboard_request_mojo(
    method: str,
    url: str,
    body_text: str | None = None,
    authorization: str | None = None,
    x_og_session: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    accept: str | None = None,
    x_og_ingest_token: str | None = None,
    x_goog_api_key: str | None = None,
    host: str | None = None,
    x_forwarded_proto: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Mojo-interop wrapper around :func:`handle_dashboard_request`.

    Recovers raw bytes from flare's byte-preserving ``Request.text()``
    before handing the body to the in-process ASGI dispatcher.
    """
    return handle_dashboard_request(
        method,
        url,
        _mojo_raw_bytes(body_text) if body_text else None,
        authorization,
        x_og_session,
        content_type,
        request_id,
        accept,
        x_og_ingest_token,
        x_goog_api_key,
        host,
        x_forwarded_proto,
        content_encoding,
    )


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
    if isinstance(exc, UpstreamError):
        code = upstream_error_code(exc)
        return {
            "status": 502,
            "body": _json_dumps(upstream_envelope(code)),
            "headers": [
                ["x-og-error-code", code],
                ["x-should-retry", "true"],
            ],
        }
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


_DIALECT_EXPORTS = {
    "DialectStreamHandle",
    "handle_gemini",
    "handle_gemini_files_request",
    "handle_gemini_request",
    "handle_http_request",
    "handle_http_request_mojo",
    "handle_dashboard_request",
    "handle_api_request",
    "handle_gemini_files",
    "handle_anthropic_messages",
    "handle_anthropic_count_tokens",
    "handle_messages",
    "handle_messages_count_tokens",
    "handle_messages_request",
    "handle_responses",
    "handle_responses_not_found",
    "handle_responses_request",
}


def __getattr__(name: str) -> Any:
    """Lazily expose dialect bridge helpers without an import cycle.

    Dialect modules import routing/chat from this package; importing them
    at package initialisation time would run before those submodules are
    defined. PEP 562 module-level ``__getattr__`` keeps
    ``from opengateway.mojo_bridge import handle_responses_request``
    working while avoiding the cycle.
    """
    if name in _DIALECT_EXPORTS:
        from opengateway.mojo_bridge import dialects as _dialects

        return getattr(_dialects, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
