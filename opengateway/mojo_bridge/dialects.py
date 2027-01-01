"""Synchronous dialect entry points called by Mojo and reusable testable bridge.

These mirror ``handle_chat_completions`` for the OpenAI Responses,
Anthropic Messages and Gemini GenerateContent dialects. Each handler
authenticates before parsing the body, validates its dialect rules,
translates to the canonical request, and delegates to the shared
:mod:`opengateway.dialects.pipeline`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from opengateway.dialects import anthropic as anthropic_dialect
from opengateway.dialects import gemini as gemini_dialect
from opengateway.dialects import responses as responses_dialect
from opengateway.dialects.auth import (
    authenticate_anthropic,
    authenticate_gemini,
    authenticate_openai,
    parse_anthropic_beta,
    validate_anthropic_version,
)
from opengateway.dialects.pipeline import (
    PreparedDialect,
    count_input_tokens,
    dialect_stream_frames,
    execute_unary,
    format_gateway_error,
    prepare_dialect_request,
    record_count_tokens_trace,
    save_responses_history,
)
from opengateway.errors import (
    GatewayError,
    InvalidRequestError,
    to_gateway_error,
)
from opengateway.gemini_files import (
    delete_file,
    get_file,
    list_files,
    parse_upload,
    store_file,
)
from opengateway.mojo_bridge.models import handle_models_request
from opengateway.traces import TraceContext, new_trace

logger = logging.getLogger("opengateway.mojo_bridge.dialects")

_DATA = 0
_EOF = 2
_QUEUE_MAXSIZE = 64


def _parse_json_object(
    body_text: str | bytes | dict[str, Any],
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    from opengateway.mojo_bridge import _parse_json_object as parse_body

    if isinstance(body_text, dict):
        return dict(body_text)
    header_map = headers or {}
    content_type = header_map.get("content-type")
    content_encoding = header_map.get("content-encoding")
    if isinstance(body_text, bytes):
        return parse_body(body_text, content_type=content_type, content_encoding=content_encoding)
    from opengateway.request_validation import parse_json_text

    return parse_json_text(body_text)


def _build_headers(
    headers: Mapping[str, str] | None = None,
    *,
    authorization: str | None = None,
    x_api_key: str | None = None,
    x_goog_api_key: str | None = None,
    anthropic_version: str | None = None,
    anthropic_beta: str | None = None,
    content_type: str | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    if headers:
        for raw_name, raw_value in headers.items():
            if raw_value is not None:
                result[str(raw_name).lower()] = str(raw_value)
    for header_name, header_value in (
        ("authorization", authorization),
        ("x-api-key", x_api_key),
        ("x-goog-api-key", x_goog_api_key),
        ("anthropic-version", anthropic_version),
        ("anthropic-beta", anthropic_beta),
        ("content-type", content_type),
    ):
        if header_value is not None:
            result[header_name] = str(header_value)
    return result


def _trace_headers(
    request_id: str | None,
    trace_header: str | None,
    trace_text_header: str | None,
    session_header: str | None,
    project_header: str | None,
    tags_header: str | None,
) -> tuple[str, dict[str, str]]:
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
    return request_id or f"req-{time.perf_counter_ns()}", headers


def _make_trace(
    auth: Any,
    *,
    request_id: str,
    headers: dict[str, str],
    authorization: str | None,
) -> TraceContext:
    return new_trace(
        request_id=request_id,
        headers=headers,
        key_id=auth.key_id,
        authorization=authorization,
        workspace=getattr(auth, "workspace_id", None),
    )


class DialectStreamHandle:
    """Bounded queue pump for a dialect-native SSE stream."""

    def __init__(
        self,
        prepared: PreparedDialect,
        translator: Any,
        trace: TraceContext,
    ) -> None:
        self._prepared = prepared
        self._translator = translator
        self._trace = trace
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._pump,
            name="opengateway-dialect-stream",
            daemon=True,
        )
        self._thread.start()

    def next_chunk(self, timeout_s: float) -> tuple[int, str]:
        try:
            item = self._queue.get(timeout=timeout_s)
        except queue.Empty:
            return (_DATA, "")
        if item is None:
            return (_EOF, "")
        return (_DATA, item)

    def cancel(self) -> None:
        self._cancel.set()

    def _pump(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception:
            logger.exception("dialect streaming pump crashed")
        finally:
            self._offer(None)

    async def _run(self) -> None:
        try:
            async for frame in dialect_stream_frames(
                self._prepared, self._translator, self._trace, opened=None
            ):
                if self._cancel.is_set():
                    return
                self._offer(frame)
        except Exception as exc:
            error = to_gateway_error(exc)
            self._offer(self._translator.error(error))

    def _offer(self, item: str | None, deadline_s: float = 2.0) -> None:
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if self._cancel.is_set() and item is not None:
                return
            try:
                self._queue.put(item, timeout=0.05)
                return
            except queue.Full:
                continue


# ── OpenAI Responses ────────────────────────────────────────────────────────


def handle_responses_request(
    body_text: str | bytes | dict[str, Any],
    authorization: str | None = None,
    fidelity_header: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    header_map = _build_headers(headers, authorization=authorization)
    try:
        auth = authenticate_openai(header_map)
    except Exception as exc:
        return format_gateway_error(exc, "openai", request_id)
    trace_id, trace_headers = _trace_headers(
        request_id,
        trace_header,
        trace_text_header,
        session_header,
        project_header,
        tags_header,
    )
    authorization_value = header_map.get("authorization")
    trace = _make_trace(
        auth, request_id=trace_id, headers=trace_headers, authorization=authorization_value
    )
    try:
        payload = _parse_json_object(body_text, headers=header_map)
        trace.take_request(payload)
        parsed = responses_dialect.parse_responses_request(payload)
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=fidelity_header,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=header_map.get("x-og-max-attempts"),
            trace=trace,
        )
        if parsed.stream:
            translator = responses_dialect.ResponsesStreamTranslator(parsed)
            handle = DialectStreamHandle(prepared, translator, trace)
            handle.start()
            return {
                "status": 200,
                "handle": handle,
                "headers": [[name, value] for name, value in prepared.response_headers.items()],
            }
        envelope = asyncio.run(execute_unary(prepared, trace))
        result = responses_dialect.response_from_chat(envelope, parsed)
        save_responses_history(prepared, responses_dialect.history_message_from_chat(envelope))
        return {
            "status": 200,
            "body": json.dumps(result),
            "headers": [[name, value] for name, value in prepared.response_headers.items()],
        }
    except Exception as exc:
        error = to_gateway_error(exc)
        if trace is not None and not getattr(trace, "_submitted", False):
            trace.finish_error(error)
            trace.submit()
        return format_gateway_error(exc, "openai", request_id=trace_id)


def handle_responses(
    body_text: str | bytes | dict[str, Any],
    authorization: str | None = None,
    fidelity_header: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Alias for :func:`handle_responses_request`."""
    return handle_responses_request(body_text, authorization, fidelity_header, **kwargs)


def handle_responses_not_found(
    request_id: str | None = None,
    *,
    headers: Mapping[str, str] | None = None,
    authorization: str | None = None,
) -> dict[str, Any]:
    header_map = _build_headers(headers, authorization=authorization)
    try:
        authenticate_openai(header_map)
    except Exception as exc:
        return format_gateway_error(exc, "openai", request_id)
    return format_gateway_error(GatewayError("Not Found", code="not_found"), "openai", request_id)


# ── Anthropic Messages ──────────────────────────────────────────────────────


def handle_messages_request(
    body_text: str | bytes | dict[str, Any],
    authorization: str | None = None,
    fidelity_header: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    x_api_key: str | None = None,
    anthropic_version: str | None = None,
    anthropic_beta: str | None = None,
    headers: Mapping[str, str] | None = None,
    count_tokens: bool = False,
) -> dict[str, Any]:
    header_map = _build_headers(
        headers,
        authorization=authorization,
        x_api_key=x_api_key,
        anthropic_version=anthropic_version,
        anthropic_beta=anthropic_beta,
    )
    try:
        auth = authenticate_anthropic(header_map)
    except Exception as exc:
        return format_gateway_error(exc, "anthropic", request_id)
    trace_id, trace_headers = _trace_headers(
        request_id,
        trace_header,
        trace_text_header,
        session_header,
        project_header,
        tags_header,
    )
    authorization_value = header_map.get("authorization") or header_map.get("x-api-key")
    trace = _make_trace(
        auth, request_id=trace_id, headers=trace_headers, authorization=authorization_value
    )
    try:
        validate_anthropic_version(header_map)
        beta = parse_anthropic_beta(header_map)
        payload = _parse_json_object(body_text, headers=header_map)
        trace.take_request(payload)
        parsed = anthropic_dialect.parse_anthropic_request(payload, count_tokens=count_tokens)
        parsed.metadata["anthropic_beta"] = beta
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=fidelity_header,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=header_map.get("x-og-max-attempts"),
            trace=trace,
        )
        if count_tokens:
            tokens = count_input_tokens(prepared)
            record_count_tokens_trace(prepared, trace, tokens)
            return {
                "status": 200,
                "body": json.dumps({"input_tokens": tokens}),
                "headers": [[name, value] for name, value in prepared.response_headers.items()],
            }
        if parsed.stream:
            translator = anthropic_dialect.AnthropicStreamTranslator(parsed)
            handle = DialectStreamHandle(prepared, translator, trace)
            handle.start()
            return {
                "status": 200,
                "handle": handle,
                "headers": [[name, value] for name, value in prepared.response_headers.items()],
            }
        envelope = asyncio.run(execute_unary(prepared, trace))
        result = anthropic_dialect.anthropic_message_from_chat(envelope, parsed)
        return {
            "status": 200,
            "body": json.dumps(result),
            "headers": [[name, value] for name, value in prepared.response_headers.items()],
        }
    except Exception as exc:
        error = to_gateway_error(exc)
        if trace is not None and not getattr(trace, "_submitted", False):
            trace.finish_error(error)
            trace.submit()
        return format_gateway_error(exc, "anthropic", request_id=trace_id)


def handle_messages(
    body_text: str | bytes | dict[str, Any],
    authorization: str | None = None,
    fidelity_header: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return handle_messages_request(body_text, authorization, fidelity_header, **kwargs)


def handle_messages_count_tokens(
    body_text: str | bytes | dict[str, Any],
    authorization: str | None = None,
    fidelity_header: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return handle_messages_request(
        body_text, authorization, fidelity_header, count_tokens=True, **kwargs
    )


# ── Gemini GenerateContent ─────────────────────────────────────────────────


def handle_gemini_request(
    method: str,
    url: str,
    body_text: str | bytes,
    x_goog_api_key: str | None = None,
    authorization: str | None = None,
    fidelity_header: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    header_map = _build_headers(
        headers,
        authorization=authorization,
        x_goog_api_key=x_goog_api_key,
    )
    try:
        auth = authenticate_gemini(header_map)
    except Exception as exc:
        return format_gateway_error(exc, "gemini", request_id)
    trace_id, trace_headers = _trace_headers(
        request_id,
        trace_header,
        trace_text_header,
        session_header,
        project_header,
        tags_header,
    )
    trace = _make_trace(
        auth,
        request_id=trace_id,
        headers=trace_headers,
        authorization=header_map.get("x-goog-api-key"),
    )
    try:
        parts = urlsplit(url)
        model, gemini_method = gemini_dialect.parse_gemini_path(parts.path)
        gemini_dialect.validate_gemini_query(gemini_method, parts.query)
        if method.upper() != "POST":
            raise GatewayError("Method Not Allowed", code="method_not_allowed")
        payload = _parse_json_object(body_text, headers=header_map)
        trace.take_request(payload)
        parsed = gemini_dialect.parse_gemini_request(payload, model=model, method=gemini_method)
        prepared = prepare_dialect_request(
            parsed,
            auth,
            fidelity_header=fidelity_header,
            provider_header=provider_header,
            provider_order_header=provider_order_header,
            workspace_id=getattr(auth, "workspace_id", None),
            max_attempts_header=header_map.get("x-og-max-attempts"),
            trace=trace,
        )
        if gemini_method == "countTokens":
            tokens = count_input_tokens(prepared)
            record_count_tokens_trace(prepared, trace, tokens)
            return {
                "status": 200,
                "body": json.dumps({"totalTokens": tokens}),
                "headers": [[name, value] for name, value in prepared.response_headers.items()],
            }
        if gemini_method == "streamGenerateContent":
            translator = gemini_dialect.GeminiStreamTranslator(parsed)
            handle = DialectStreamHandle(prepared, translator, trace)
            handle.start()
            return {
                "status": 200,
                "handle": handle,
                "headers": [[name, value] for name, value in prepared.response_headers.items()],
            }
        envelope = asyncio.run(execute_unary(prepared, trace))
        result = gemini_dialect.gemini_response_from_chat(envelope, parsed)
        return {
            "status": 200,
            "body": json.dumps(result),
            "headers": [[name, value] for name, value in prepared.response_headers.items()],
        }
    except Exception as exc:
        error = to_gateway_error(exc)
        if trace is not None and not getattr(trace, "_submitted", False):
            trace.finish_error(error)
            trace.submit()
        return format_gateway_error(exc, "gemini", request_id=trace_id)


def handle_gemini(
    method: str,
    url: str,
    body_text: str | bytes,
    x_goog_api_key: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return handle_gemini_request(method, url, body_text, x_goog_api_key, **kwargs)


# ── Gemini Files ────────────────────────────────────────────────────────────


def handle_gemini_files_request(
    method: str,
    url: str,
    body: str | bytes = b"",
    x_goog_api_key: str | None = None,
    authorization: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    header_map = _build_headers(
        headers,
        authorization=authorization,
        x_goog_api_key=x_goog_api_key,
        content_type=content_type,
    )
    try:
        auth = authenticate_gemini(header_map)
    except Exception as exc:
        return format_gateway_error(exc, "gemini", request_id)
    try:
        parts = urlsplit(url)
        path = parts.path
        query = parse_qsl(parts.query, keep_blank_values=True)
        raw_body = body.encode("utf-8") if isinstance(body, str) else body
        from opengateway.config import get_settings

        settings = get_settings()
        upload_limit = max(
            int(settings.max_json_body_bytes),
            int(settings.gemini_files_max_file_bytes) * 2 + 1024 * 1024,
        )
        if len(raw_body) > upload_limit:
            raise InvalidRequestError(f"request body exceeds maximum size ({upload_limit} bytes)")
        verb = method.upper()
        if verb == "POST" and path in {"/upload/v1beta/files", "/upload/v1/files"}:
            for name, value in query:
                if name != "uploadType":
                    raise InvalidRequestError(f"unsupported query parameter: {name}", param=name)
                if value == "resumable":
                    raise InvalidRequestError(
                        "resumable file uploads are not supported", param="uploadType"
                    )
                if value not in {"", "multipart", "media"}:
                    raise InvalidRequestError(
                        f"unsupported uploadType: {value}", param="uploadType"
                    )
            metadata, data, filename, part_mime = parse_upload(
                header_map.get("content-type", "application/octet-stream"),
                raw_body,
                filename=header_map.get("x-goog-upload-file-name"),
            )
            mime_type = str(metadata.get("mimeType") or metadata.get("mime_type") or part_mime)
            display_name = metadata.get("displayName") or metadata.get("display_name") or filename
            if content_type is None:
                content_type = header_map.get("content-type")
            resource = store_file(
                str(auth.key_id),
                data=data,
                mime_type=mime_type,
                display_name=str(display_name) if display_name else None,
            )
            return {
                "status": 200,
                "body": json.dumps({"file": resource}),
                "headers": [],
            }
        if verb == "GET" and path.rstrip("/") == "/v1/files":
            allowed = {"pageSize", "pageToken"}
            for name, _value in query:
                if name not in allowed:
                    raise InvalidRequestError(f"unsupported query parameter: {name}", param=name)
            return {
                "status": 200,
                "body": json.dumps(list_files(str(auth.key_id))),
                "headers": [],
            }
        prefix = "/v1/files/"
        if path.startswith(prefix):
            name = path[len(prefix) :]
            if verb == "GET" and name:
                return {
                    "status": 200,
                    "body": json.dumps(get_file(str(auth.key_id), name)),
                    "headers": [],
                }
            if verb == "DELETE" and name:
                return {
                    "status": 200,
                    "body": json.dumps(delete_file(str(auth.key_id), name)),
                    "headers": [],
                }
        raise GatewayError("Not Found", code="not_found")
    except Exception as exc:
        return format_gateway_error(exc, "gemini", request_id)


# ── Generic dispatcher for Mojo AppShell ────────────────────────────────────


def _mojo_latin1_bytes(body_text: str | bytes) -> bytes:
    """Recover raw HTTP bytes from Mojo's ``Request.text()`` representation.

    flare's ``Request.text()`` maps each body byte ``b`` to the Unicode
    codepoint ``U+00b`` (not a UTF-8 decode). When that string crosses
    into Python, ``str.encode("latin-1")`` reconstructs the original byte
    sequence exactly — preserving both non-ASCII UTF-8 JSON and binary
    multipart uploads.
    """
    if isinstance(body_text, bytes):
        return body_text
    if not body_text:
        return b""
    try:
        return body_text.encode("latin-1")
    except UnicodeEncodeError:
        return body_text.encode("utf-8")


def _error_dialect_for(
    path: str,
    *,
    x_goog_api_key: str | None,
    headers: Mapping[str, str],
) -> str:
    """Mirror ``opengateway.main._error_dialect_for_request``."""
    if x_goog_api_key or headers.get("x-goog-api-key"):
        return "gemini"
    if path.startswith(("/upload/", "/v1/files")):
        return "gemini"
    if path.startswith("/v1/models/") and ":" in path:
        return "gemini"
    if path.startswith("/v1/messages"):
        return "anthropic"
    return "openai"


def _method_not_allowed_envelope(
    allowed: list[str],
    dialect: str,
    request_id: str | None,
) -> dict[str, Any]:
    error = GatewayError("Method Not Allowed", code="method_not_allowed")
    envelope = format_gateway_error(error, dialect, request_id)
    headers = list(envelope.get("headers", []))
    headers.append(["allow", ", ".join(allowed)])
    envelope["headers"] = headers
    return envelope


def _not_found_envelope(dialect: str, request_id: str | None) -> dict[str, Any]:
    return format_gateway_error(GatewayError("Not Found", code="not_found"), dialect, request_id)


def handle_http_request(
    method: str,
    url: str,
    body_text: str | bytes = "",
    *,
    authorization: str | None = None,
    x_api_key: str | None = None,
    x_goog_api_key: str | None = None,
    anthropic_version: str | None = None,
    anthropic_beta: str | None = None,
    fidelity_header: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    headers: Mapping[str, str] | None = None,
    max_attempts_header: str | None = None,
    x_goog_upload_file_name: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Route a dialect HTTP request from the Mojo AppShell to the right bridge.

    The method/path matrix mirrors the FastAPI routes in
    ``opengateway/main.py``: unsupported methods return a coded 405 with
    an ``Allow`` header, auth runs before body parsing, and dialect-native
    error shapes are selected by the same path/header rules as FastAPI.
    """
    parts = urlsplit(url)
    path = parts.path
    verb = method.upper()
    merged_headers: dict[str, str] = dict(headers or {})
    if max_attempts_header is not None:
        merged_headers["x-og-max-attempts"] = max_attempts_header
    if x_goog_upload_file_name is not None:
        merged_headers["x-goog-upload-file-name"] = x_goog_upload_file_name
    if content_type is not None:
        merged_headers["content-type"] = content_type
    if content_encoding is not None:
        merged_headers["content-encoding"] = content_encoding
    headers = merged_headers
    dialect = _error_dialect_for(path, x_goog_api_key=x_goog_api_key, headers=headers)
    common: dict[str, Any] = {
        "fidelity_header": fidelity_header,
        "request_id": request_id,
        "trace_header": trace_header,
        "trace_text_header": trace_text_header,
        "session_header": session_header,
        "project_header": project_header,
        "tags_header": tags_header,
        "provider_header": provider_header,
        "provider_order_header": provider_order_header,
        "headers": headers,
    }

    # ── /v1/responses ───────────────────────────────────────────────────
    if path == "/v1/responses":
        if verb == "POST":
            return handle_responses_request(body_text, authorization=authorization, **common)
        return _method_not_allowed_envelope(["POST"], dialect, request_id)
    if path.startswith("/v1/responses/"):
        if verb in {"GET", "DELETE", "POST", "PUT", "PATCH"}:
            return handle_responses_not_found(
                request_id, headers=headers, authorization=authorization
            )
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], dialect, request_id
        )

    # ── /v1/messages ────────────────────────────────────────────────────
    if path == "/v1/messages":
        if verb == "POST":
            return handle_messages_request(
                body_text,
                authorization=authorization,
                x_api_key=x_api_key,
                anthropic_version=anthropic_version,
                anthropic_beta=anthropic_beta,
                **common,
            )
        return _method_not_allowed_envelope(["POST"], dialect, request_id)
    if path == "/v1/messages/count_tokens":
        if verb == "POST":
            return handle_messages_request(
                body_text,
                authorization=authorization,
                x_api_key=x_api_key,
                anthropic_version=anthropic_version,
                anthropic_beta=anthropic_beta,
                count_tokens=True,
                **common,
            )
        if verb in {"GET", "DELETE", "PUT", "PATCH"}:
            auth_headers = _build_headers(
                headers,
                authorization=authorization,
                x_api_key=x_api_key,
                anthropic_version=anthropic_version,
                anthropic_beta=anthropic_beta,
            )
            try:
                authenticate_anthropic(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "anthropic", request_id)
            return _not_found_envelope("anthropic", request_id)
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], dialect, request_id
        )
    if path.startswith("/v1/messages/"):
        if verb in {"GET", "DELETE", "PUT", "PATCH"}:
            auth_headers = _build_headers(
                headers,
                authorization=authorization,
                x_api_key=x_api_key,
                anthropic_version=anthropic_version,
                anthropic_beta=anthropic_beta,
            )
            try:
                authenticate_anthropic(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "anthropic", request_id)
            return _not_found_envelope("anthropic", request_id)
        return _method_not_allowed_envelope(["DELETE", "GET", "PATCH", "PUT"], dialect, request_id)

    # ── /v1/models (discovery + Gemini GenerateContent) ─────────────────
    if path == "/v1/models":
        if verb == "GET":
            return handle_models_request(url, authorization, x_goog_api_key)
        if verb == "POST":
            auth_headers = _build_headers(
                headers, authorization=authorization, x_goog_api_key=x_goog_api_key
            )
            try:
                authenticate_gemini(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "gemini", request_id)
            return _not_found_envelope("gemini", request_id)
        return _method_not_allowed_envelope(["GET"], dialect, request_id)
    if path.startswith("/v1/models/"):
        if verb == "GET" and ":" not in path:
            return handle_models_request(url, authorization, x_goog_api_key)
        if verb in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            return handle_gemini_request(
                method,
                url,
                body_text,
                x_goog_api_key=x_goog_api_key,
                authorization=authorization,
                **common,
            )
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], dialect, request_id
        )

    # ── Gemini Files / uploads ──────────────────────────────────────────
    if path in {"/upload/v1beta/files", "/upload/v1/files"}:
        if verb == "POST":
            return handle_gemini_files_request(
                method,
                url,
                body_text,
                x_goog_api_key=x_goog_api_key,
                authorization=authorization,
                content_type=content_type,
                request_id=request_id,
                headers=headers,
            )
        if verb in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            auth_headers = _build_headers(
                headers, authorization=authorization, x_goog_api_key=x_goog_api_key
            )
            try:
                authenticate_gemini(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "gemini", request_id)
            return _not_found_envelope("gemini", request_id)
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], dialect, request_id
        )
    if path.startswith("/upload/"):
        if verb in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            auth_headers = _build_headers(
                headers, authorization=authorization, x_goog_api_key=x_goog_api_key
            )
            try:
                authenticate_gemini(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "gemini", request_id)
            return _not_found_envelope("gemini", request_id)
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], dialect, request_id
        )
    if path == "/v1/files":
        if verb == "GET":
            return handle_gemini_files_request(
                method,
                url,
                body_text,
                x_goog_api_key=x_goog_api_key,
                authorization=authorization,
                content_type=content_type,
                request_id=request_id,
                headers=headers,
            )
        return _method_not_allowed_envelope(["GET"], "gemini", request_id)
    if path.startswith("/v1/files/"):
        if verb in {"GET", "DELETE"}:
            return handle_gemini_files_request(
                method,
                url,
                body_text,
                x_goog_api_key=x_goog_api_key,
                authorization=authorization,
                content_type=content_type,
                request_id=request_id,
                headers=headers,
            )
        if verb in {"POST", "PUT", "PATCH"}:
            auth_headers = _build_headers(
                headers, authorization=authorization, x_goog_api_key=x_goog_api_key
            )
            try:
                authenticate_gemini(auth_headers)
            except Exception as exc:
                return format_gateway_error(exc, "gemini", request_id)
            return _not_found_envelope("gemini", request_id)
        return _method_not_allowed_envelope(
            ["DELETE", "GET", "PATCH", "POST", "PUT"], "gemini", request_id
        )

    return _not_found_envelope(dialect, request_id)


def handle_http_request_mojo(
    method: str,
    url: str,
    body_text: str,
    authorization: str | None = None,
    x_api_key: str | None = None,
    x_goog_api_key: str | None = None,
    anthropic_version: str | None = None,
    anthropic_beta: str | None = None,
    fidelity_header: str | None = None,
    content_type: str | None = None,
    request_id: str | None = None,
    trace_header: str | None = None,
    trace_text_header: str | None = None,
    session_header: str | None = None,
    project_header: str | None = None,
    tags_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    max_attempts_header: str | None = None,
    x_goog_upload_file_name: str | None = None,
    content_encoding: str | None = None,
) -> dict[str, Any]:
    """Positional-argument wrapper for the Mojo AppShell interop.

    ``body_text`` is the latin-1-preserving string produced by flare's
    ``Request.text()``; convert it back to raw bytes before dispatch so
    UTF-8 JSON and binary uploads are lossless.
    """
    return handle_http_request(
        method,
        url,
        _mojo_latin1_bytes(body_text),
        authorization=authorization,
        x_api_key=x_api_key,
        x_goog_api_key=x_goog_api_key,
        anthropic_version=anthropic_version,
        anthropic_beta=anthropic_beta,
        fidelity_header=fidelity_header,
        content_type=content_type,
        request_id=request_id,
        trace_header=trace_header,
        trace_text_header=trace_text_header,
        session_header=session_header,
        project_header=project_header,
        tags_header=tags_header,
        provider_header=provider_header,
        provider_order_header=provider_order_header,
        max_attempts_header=max_attempts_header,
        x_goog_upload_file_name=x_goog_upload_file_name,
        content_encoding=content_encoding,
    )


# Friendly aliases used by callers/tests.
handle_api_request = handle_http_request
handle_gemini_files = handle_gemini_files_request
handle_anthropic_messages = handle_messages_request
handle_anthropic_count_tokens = handle_messages_count_tokens
