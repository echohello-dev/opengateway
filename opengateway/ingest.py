"""OTLP/HTTP JSON trace ingest (ADR-010, issue #142).

External SDKs and exporters can ``POST /observability/v1/traces`` with a
write-only ingest token. Validated OTLP JSON spans are normalised and stored
in the same trace store as gateway traffic, with the raw span preserved
under ``otlp`` for inspection. Ingest is not re-exported to avoid loops.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from opengateway.config import get_settings
from opengateway.errors import InvalidRequestError
from opengateway.traces import record_trace

MAX_INGEST_SPANS = 1000
MAX_ATTRIBUTES = 128
MAX_ATTRIBUTE_DEPTH = 8
MAX_ATTRIBUTE_ITEMS = 128
MAX_ATTRIBUTE_KEY_LENGTH = 256
MAX_ATTRIBUTE_STRING_LENGTH = 8192
MAX_SPAN_NAME_LENGTH = 512
_SENSITIVE_TEXT_ATTRS = frozenset(
    {
        "gateway.prompt_text",
        "gateway.response_text",
        "gateway.tool_text",
        "gen_ai.prompt",
        "gen_ai.completion",
    }
)


def _decode_value(value: Any, *, depth: int = 0) -> Any:
    if depth > MAX_ATTRIBUTE_DEPTH:
        raise InvalidRequestError("OTLP attribute nesting exceeds maximum depth")
    if not isinstance(value, Mapping):
        return value
    if "stringValue" in value:
        text = str(value.get("stringValue") or "")
        if len(text) > MAX_ATTRIBUTE_STRING_LENGTH:
            raise InvalidRequestError("OTLP attribute string exceeds maximum length")
        return text
    if "intValue" in value:
        raw_int = value.get("intValue")
        if raw_int is None:
            return None
        try:
            return int(raw_int)
        except (TypeError, ValueError):
            return raw_int
    if "doubleValue" in value:
        raw_float = value.get("doubleValue")
        if raw_float is None:
            return None
        try:
            return float(raw_float)
        except (TypeError, ValueError):
            return raw_float
    if "boolValue" in value:
        return bool(value.get("boolValue"))
    if "arrayValue" in value:
        array = value.get("arrayValue")
        if isinstance(array, Mapping):
            values = array.get("values")
            if isinstance(values, list):
                if len(values) > MAX_ATTRIBUTE_ITEMS:
                    raise InvalidRequestError("OTLP attribute array exceeds maximum items")
                return [_decode_value(item, depth=depth + 1) for item in values]
        return []
    if "kvlistValue" in value:
        kvlist = value.get("kvlistValue")
        if isinstance(kvlist, Mapping):
            values = kvlist.get("values")
            if isinstance(values, list):
                if len(values) > MAX_ATTRIBUTE_ITEMS:
                    raise InvalidRequestError("OTLP attribute map exceeds maximum items")
                return {
                    str(item.get("key")): _decode_value(item.get("value"), depth=depth + 1)
                    for item in values
                    if isinstance(item, Mapping)
                }
        return {}
    if "bytesValue" in value:
        return value.get("bytesValue")
    return None


def decode_attributes(value: Any) -> dict[str, Any]:
    """Decode a bounded OTLP attribute list into ``{key: python value}``."""
    attributes: dict[str, Any] = {}
    if not isinstance(value, list):
        return attributes
    if len(value) > MAX_ATTRIBUTES:
        raise InvalidRequestError(f"OTLP span exceeds {MAX_ATTRIBUTES} attributes")
    for item in value:
        if not isinstance(item, Mapping):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not key:
            continue
        if len(key) > MAX_ATTRIBUTE_KEY_LENGTH:
            raise InvalidRequestError("OTLP attribute key exceeds maximum length")
        attributes[key] = _decode_value(item.get("value"))
    return attributes


def _str_attr(attrs: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = attrs.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _int_attr(attrs: Mapping[str, Any], *names: str) -> int:
    for name in names:
        value = attrs.get(name)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _float_attr(attrs: Mapping[str, Any], *names: str) -> float:
    for name in names:
        value = attrs.get(name)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _list_attr(attrs: Mapping[str, Any], *names: str) -> list[str]:
    for name in names:
        value = attrs.get(name)
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        if isinstance(value, str) and value:
            return [part.strip() for part in value.split(",") if part.strip()]
    return []


def validate_otlp_request(
    payload: Any,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """Validate an OTLP JSON request and return ``(span, resource, scope, attrs)`` tuples."""
    try:
        return _validate_otlp_request(payload)
    except RecursionError as exc:
        raise InvalidRequestError("OTLP request nesting is too deep") from exc


def _validate_otlp_request(
    payload: Any,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    if not isinstance(payload, Mapping):
        raise InvalidRequestError("OTLP trace request must be a JSON object")
    resource_spans = payload.get("resourceSpans")
    if not isinstance(resource_spans, list):
        raise InvalidRequestError("OTLP trace request requires resourceSpans array")
    result: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for resource_span in resource_spans:
        if not isinstance(resource_span, Mapping):
            raise InvalidRequestError("resourceSpans entries must be objects")
        resource_obj = resource_span.get("resource")
        resource = (
            decode_attributes(resource_obj.get("attributes"))
            if isinstance(resource_obj, Mapping)
            else {}
        )
        scope_spans = resource_span.get("scopeSpans", [])
        if not isinstance(scope_spans, list):
            raise InvalidRequestError("scopeSpans must be an array")
        for scope_span in scope_spans:
            if not isinstance(scope_span, Mapping):
                raise InvalidRequestError("scopeSpans entries must be objects")
            scope_obj = scope_span.get("scope")
            scope = dict(scope_obj) if isinstance(scope_obj, Mapping) else {}
            spans = scope_span.get("spans", [])
            if not isinstance(spans, list):
                raise InvalidRequestError("spans must be an array")
            for span in spans:
                if not isinstance(span, Mapping):
                    raise InvalidRequestError("span entries must be objects")
                trace_id = span.get("traceId")
                span_id = span.get("spanId")
                if not isinstance(trace_id, str) or not trace_id.strip():
                    raise InvalidRequestError("span requires traceId")
                if len(trace_id) > 128:
                    raise InvalidRequestError("span traceId is too long")
                if not isinstance(span_id, str) or not span_id.strip():
                    raise InvalidRequestError("span requires spanId")
                if len(span_id) > 128:
                    raise InvalidRequestError("span spanId is too long")
                name = span.get("name")
                if name is not None and not isinstance(name, str):
                    raise InvalidRequestError("span name must be a string")
                if isinstance(name, str) and len(name) > MAX_SPAN_NAME_LENGTH:
                    raise InvalidRequestError("span name is too long")
                if (
                    isinstance(span.get("attributes"), list)
                    and len(span["attributes"]) > MAX_ATTRIBUTES
                ):
                    raise InvalidRequestError(f"OTLP span exceeds {MAX_ATTRIBUTES} attributes")
                attrs = decode_attributes(span.get("attributes"))
                result.append((dict(span), resource, scope, attrs))
                if len(result) > MAX_INGEST_SPANS:
                    raise InvalidRequestError(
                        f"OTLP trace request exceeds {MAX_INGEST_SPANS} spans"
                    )
    return result


def _ns_to_seconds(value: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric = int(str(value))
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    return numeric / 1_000_000_000


def _strip_text_attributes(value: Any) -> Any:
    """Return a deep copy with prompt/response/tool text attributes removed."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key == "attributes" and isinstance(item, list):
                kept = []
                for attr in item:
                    if isinstance(attr, Mapping) and attr.get("key") in _SENSITIVE_TEXT_ATTRS:
                        continue
                    kept.append(_strip_text_attributes(attr))
                result[key] = kept
            else:
                result[key] = _strip_text_attributes(item)
        return result
    if isinstance(value, list):
        return [_strip_text_attributes(item) for item in value]
    return value


def _span_to_record(
    span: Mapping[str, Any],
    resource: Mapping[str, Any],
    scope: Mapping[str, Any],
    attrs: Mapping[str, Any],
    *,
    workspace_scope: str | None = None,
    capture_text: bool = False,
) -> dict[str, Any]:
    trace_id = str(span.get("traceId"))
    span_id = str(span.get("spanId"))
    started_at = _ns_to_seconds(span.get("startTimeUnixNano"))
    ended_at = _ns_to_seconds(span.get("endTimeUnixNano"))
    now = time.time()
    started_at = started_at if started_at is not None else now
    ended_at = ended_at if ended_at is not None else started_at
    duration_ms = _float_attr(attrs, "gateway.duration_ms")
    if duration_ms <= 0 and ended_at >= started_at:
        duration_ms = round((ended_at - started_at) * 1000.0, 3)
    status_obj = span.get("status")
    status_code_raw = status_obj.get("code") if isinstance(status_obj, Mapping) else None
    is_error = str(status_code_raw) == "2"
    outcome = "error" if is_error else "success"
    request_id = (
        _str_attr(
            attrs,
            "gateway.request_id",
            "og.request_id",
            "request_id",
        )
        or trace_id
    )
    provider = _str_attr(attrs, "gen_ai.provider.name", "gen_ai.system", "provider")
    model = _str_attr(attrs, "gen_ai.request.model", "gen_ai.response.model", "model")
    prompt_tokens = _int_attr(attrs, "gen_ai.usage.input_tokens", "gateway.prompt_tokens")
    completion_tokens = _int_attr(attrs, "gen_ai.usage.output_tokens", "gateway.completion_tokens")
    total_tokens = _int_attr(attrs, "gen_ai.usage.total_tokens", "gateway.total_tokens")
    if total_tokens <= 0 and (prompt_tokens or completion_tokens):
        total_tokens = prompt_tokens + completion_tokens
    finish_reasons = _list_attr(attrs, "gen_ai.response.finish_reasons", "gateway.finish_reason")
    finish_reason = finish_reasons[0] if finish_reasons else None
    if capture_text:
        prompt_text = _str_attr(attrs, "gateway.prompt_text", "gen_ai.prompt")
        response_text = _str_attr(attrs, "gateway.response_text", "gen_ai.completion")
        tool_text = _str_attr(attrs, "gateway.tool_text")
    else:
        prompt_text = response_text = tool_text = None
    error_code = _str_attr(attrs, "error.type", "gateway.error_code")
    error_message = _str_attr(attrs, "error.message") or (
        str(status_obj.get("message"))
        if isinstance(status_obj, Mapping) and status_obj.get("message")
        else None
    )
    status_code = _int_attr(attrs, "gateway.status_code")
    if status_code <= 0:
        status_code = 500 if is_error else 200
    workspace = workspace_scope
    record: dict[str, Any] = {
        "_store_key": f"otlp:{trace_id}:{span_id}",
        "request_id": request_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "source": "otlp",
        "timestamp": datetime.fromtimestamp(started_at, UTC).isoformat(),
        "started_at": started_at,
        # Retention/order for ingested spans uses receipt time so an SDK
        # replaying old spans is not immediately swept by age retention.
        "created_at": now,
        "completed_at": datetime.fromtimestamp(ended_at, UTC).isoformat(),
        "model": model,
        "provider": provider,
        "primary_provider": _str_attr(attrs, "gateway.primary_provider") or provider,
        "fallback_used": bool(attrs.get("gateway.fallback_used", False)),
        "key_id": None,
        "key_masked": None,
        "workspace": workspace,
        "session_id": _str_attr(attrs, "gateway.session_id"),
        "project": _str_attr(attrs, "gateway.project"),
        "tags": _list_attr(attrs, "gateway.tags"),
        "stream": bool(attrs.get("gateway.stream", attrs.get("gen_ai.request.stream", False))),
        "status_code": status_code,
        "outcome": outcome,
        "error_code": error_code
        or (
            str(status_obj.get("message") or "error")
            if is_error and isinstance(status_obj, Mapping)
            else None
        ),
        "error_message": error_message,
        "duration_ms": duration_ms,
        "finish_reason": finish_reason,
        "tokens": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": 0.0,
        "tool_names": _list_attr(attrs, "gateway.tool_names"),
        "attempts": [
            {
                "provider": provider,
                "model": model,
                "outcome": outcome,
                "duration_ms": duration_ms,
                "error_code": error_code,
            }
        ],
        "text_captured": bool(prompt_text or response_text or tool_text),
        "prompt_text": prompt_text,
        "response_text": response_text,
        "tool_text": tool_text,
        "otlp": (
            {
                "resource": copy.deepcopy(dict(resource)),
                "scope": copy.deepcopy(dict(scope)),
                "span": copy.deepcopy(dict(span)),
            }
            if capture_text
            else {
                "resource": _strip_text_attributes(dict(resource)),
                "scope": _strip_text_attributes(dict(scope)),
                "span": _strip_text_attributes(dict(span)),
            }
        ),
    }
    return record


def ingest_otlp_payload(
    payload: Any,
    *,
    workspace_scope: str | None = None,
) -> dict[str, Any]:
    """Validate and store all spans in an OTLP JSON request.

    Server policy is authoritative: prompt/response/tool text and the raw
    span are only retained when ``TRACE_CAPTURE_TEXT`` is enabled, and the
    workspace is pinned to ``TRACE_INGEST_WORKSPACE_ID`` when configured
    (client ``gateway.*`` identity/cost attributes are not trusted).

    Returns ``{"accepted": n, "rejected": 0}``. Conversion/storage failures
    are counted as rejected rather than failing the whole batch; callers
    treat a completely failed write as degraded via the trace store.
    """
    settings = get_settings()
    scope_workspace = workspace_scope or settings.trace_ingest_workspace_id
    capture_text = bool(settings.trace_capture_text)
    entries = validate_otlp_request(payload)
    accepted = 0
    rejected = 0
    for span, resource, scope, attrs in entries:
        try:
            record = _span_to_record(
                span,
                resource,
                scope,
                attrs,
                workspace_scope=scope_workspace,
                capture_text=capture_text,
            )
        except Exception:
            rejected += 1
            continue
        if record_trace(record, export=False, sweep=False):
            accepted += 1
        else:
            rejected += 1
    if accepted:
        try:
            from opengateway.traces import _maybe_sweep, get_trace_store

            _maybe_sweep(get_trace_store(settings), settings)
        except Exception:
            pass
    return {"accepted": accepted, "rejected": rejected}
