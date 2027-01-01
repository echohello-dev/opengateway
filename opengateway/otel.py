"""OpenTelemetry OTLP/HTTP trace export (ADR-010, issue #142).

Traces stored by :mod:`opengateway.traces` are converted to OTLP/HTTP JSON
spans and sent to a configurable collector and/or named LLM-observability
drains. Export is deliberately non-blocking: each trace is handed to a
bounded thread pool, a slow destination is capped by a timeout (at most
10 seconds), and traces are dropped rather than delaying model traffic
when the in-flight limit is reached.

Standard ``OTEL_EXPORTER_OTLP_*`` variables are honoured. Named drains are
built from each vendor's documented environment variables and are skipped
when their required variables are absent. See ``docs/observability.md``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

import httpx

from opengateway.config import Settings, get_settings
from opengateway.traces import mask_key, recording_enabled

logger = logging.getLogger("opengateway.otel")

DEFAULT_EXPORT_TIMEOUT_SECONDS = 10.0
MAX_EXPORT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_INFLIGHT = 64
MAX_INFLIGHT = 64

_SECRET_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{6,})")


@dataclass(frozen=True, slots=True)
class OtelDestination:
    """One OTLP/HTTP traces endpoint and its headers."""

    name: str
    endpoint: str
    headers: Mapping[str, str] = field(default_factory=dict)
    service_name: str | None = None

    @property
    def url(self) -> str:
        return self.endpoint

    def public_dict(self) -> dict[str, Any]:
        """Safe status representation without header values."""
        return {
            "name": self.name,
            "endpoint": self.endpoint,
            "headers": sorted(self.headers),
        }


# ── Endpoint and header helpers ─────────────────────────────────────────────


def ensure_traces_endpoint(endpoint: str) -> str:
    """Append ``/v1/traces`` unless the URL already carries that path."""
    value = endpoint.strip()
    if not value:
        return value
    base, sep, query = value.partition("?")
    trimmed = base.rstrip("/")
    if not trimmed.endswith("/v1/traces"):
        trimmed = f"{trimmed}/v1/traces"
    return f"{trimmed}?{query}" if sep else trimmed


def parse_otel_headers(value: str | None) -> dict[str, str]:
    """Parse OTEL header lists (``key=value,key2=value2``, URL-encoded)."""
    headers: dict[str, str] = {}
    if not value:
        return headers
    for item in value.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        key, raw = part.split("=", 1)
        key = unquote(key.strip())
        raw = unquote(raw.strip())
        if key:
            headers[key] = raw
    return headers


def _env(environ: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = environ.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _basic(public: str, secret: str) -> str:
    token = base64.b64encode(f"{public}:{secret}".encode()).decode("ascii")
    return f"Basic {token}"


def _drain_endpoint(environ: Mapping[str, str], env_names: tuple[str, ...], default: str) -> str:
    override = _env(environ, *env_names)
    return ensure_traces_endpoint(override or default)


def _resolve_braintrust(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "BRAINTRUST_API_KEY", "BRAINTRUST_API_TOKEN")
    if not key:
        return None
    base = _env(environ, "BRAINTRUST_OTEL_ENDPOINT")
    if base:
        endpoint = ensure_traces_endpoint(base)
    else:
        api_url = _env(environ, "BRAINTRUST_API_URL") or "https://api.braintrust.dev"
        endpoint = ensure_traces_endpoint(api_url.rstrip("/") + "/otel/v1/traces")
    return OtelDestination(
        name="braintrust",
        endpoint=endpoint,
        headers={"Authorization": f"Bearer {key}"},
    )


def _resolve_arize(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "ARIZE_API_KEY", "ARIZE_PHOENIX_API_KEY", "PHOENIX_API_KEY")
    if not key:
        return None
    headers: dict[str, str] = {
        "api_key": key,
        "Authorization": f"Bearer {key}",
    }
    space = _env(environ, "ARIZE_SPACE_ID", "PHOENIX_SPACE_ID")
    if space:
        headers["space_id"] = space
    project = _env(environ, "ARIZE_PROJECT_NAME", "ARIZE_PROJECT")
    if project:
        headers["project_name"] = project
    endpoint = _drain_endpoint(
        environ,
        ("ARIZE_OTEL_ENDPOINT", "ARIZE_PHOENIX_ENDPOINT", "PHOENIX_COLLECTOR_ENDPOINT"),
        "https://otlp.arize.com/v1/traces",
    )
    return OtelDestination(name="arize", endpoint=endpoint, headers=headers)


def _resolve_signoz(environ: Mapping[str, str]) -> OtelDestination | None:
    endpoint_raw = _env(
        environ,
        "SIGNOZ_OTEL_ENDPOINT",
        "SIGNOZ_INGESTION_ENDPOINT",
        "SIGNOZ_ENDPOINT",
        "SIGNOZ_URL",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    )
    endpoint_override = _env(
        environ,
        "SIGNOZ_OTEL_ENDPOINT",
        "SIGNOZ_INGESTION_ENDPOINT",
        "SIGNOZ_ENDPOINT",
        "SIGNOZ_URL",
    )
    key = _env(environ, "SIGNOZ_INGESTION_KEY", "SIGNOZ_API_KEY", "SIGNOZ_ACCESS_TOKEN")
    # A generic collector endpoint alone must not turn on the SigNoz drain.
    if not endpoint_override and not key:
        return None
    if not endpoint_raw:
        return None
    headers: dict[str, str] = {}
    if key:
        headers["signoz-ingestion-key"] = key
    return OtelDestination(
        name="signoz",
        endpoint=ensure_traces_endpoint(endpoint_raw),
        headers=headers,
    )


def _resolve_langsmith(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY")
    if not key:
        return None
    endpoint_override = _env(environ, "LANGSMITH_OTEL_ENDPOINT", "LANGCHAIN_OTEL_ENDPOINT")
    if endpoint_override:
        endpoint = ensure_traces_endpoint(endpoint_override)
    else:
        base = (
            _env(environ, "LANGSMITH_ENDPOINT", "LANGCHAIN_ENDPOINT")
            or "https://api.smith.langchain.com"
        )
        endpoint = ensure_traces_endpoint(base.rstrip("/") + "/otel/v1/traces")
    return OtelDestination(
        name="langsmith",
        endpoint=endpoint,
        headers={"x-api-key": key},
    )


def _resolve_langfuse(environ: Mapping[str, str]) -> OtelDestination | None:
    public = _env(environ, "LANGFUSE_PUBLIC_KEY")
    secret = _env(environ, "LANGFUSE_SECRET_KEY")
    if not public or not secret:
        return None
    host = _env(environ, "LANGFUSE_OTEL_ENDPOINT")
    if host:
        endpoint = ensure_traces_endpoint(host)
    else:
        base = _env(environ, "LANGFUSE_HOST", "LANGFUSE_BASEURL") or "https://cloud.langfuse.com"
        endpoint = ensure_traces_endpoint(base.rstrip("/") + "/api/public/otel/v1/traces")
    return OtelDestination(
        name="langfuse",
        endpoint=endpoint,
        headers={"Authorization": _basic(public, secret)},
    )


def _resolve_weave(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "WANDB_API_KEY", "WEAVE_API_KEY")
    if not key:
        return None
    endpoint = _drain_endpoint(
        environ,
        ("WEAVE_OTEL_ENDPOINT", "WANDB_OTEL_ENDPOINT"),
        "https://trace.wandb.ai/otel/v1/traces",
    )
    return OtelDestination(
        name="weave",
        endpoint=endpoint,
        headers={"Authorization": _basic("api", key)},
    )


def _resolve_galileo(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "GALILEO_API_KEY")
    if not key:
        return None
    headers: dict[str, str] = {"Galileo-Api-Key": key}
    project = _env(environ, "GALILEO_PROJECT_ID", "GALILEO_PROJECT")
    if project:
        headers["Galileo-Project-Id"] = project
    stream = _env(environ, "GALILEO_LOG_STREAM_ID", "GALILEO_LOG_STREAM")
    if stream:
        headers["Galileo-Log-Stream-Id"] = stream
    endpoint = _drain_endpoint(
        environ,
        ("GALILEO_OTEL_ENDPOINT",),
        "https://api.galileo.ai/otel/v1/traces",
    )
    return OtelDestination(name="galileo", endpoint=endpoint, headers=headers)


def _resolve_datadog(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "DD_API_KEY", "DATADOG_API_KEY")
    if not key:
        return None
    site = _env(environ, "DD_SITE", "DATADOG_SITE") or "datadoghq.com"
    default = f"https://otlp.{site}/v1/traces"
    endpoint = _drain_endpoint(
        environ,
        ("DD_OTEL_ENDPOINT", "DATADOG_OTEL_ENDPOINT"),
        default,
    )
    return OtelDestination(
        name="datadog",
        endpoint=endpoint,
        headers={"dd-api-key": key, "dd-otlp-source": "opengateway"},
    )


def _resolve_honeycomb(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "HONEYCOMB_API_KEY")
    if not key:
        return None
    headers: dict[str, str] = {"x-honeycomb-team": key}
    dataset = _env(environ, "HONEYCOMB_DATASET")
    if dataset:
        headers["x-honeycomb-dataset"] = dataset
    endpoint = _drain_endpoint(
        environ,
        ("HONEYCOMB_OTEL_ENDPOINT",),
        "https://api.honeycomb.io/v1/traces",
    )
    return OtelDestination(name="honeycomb", endpoint=endpoint, headers=headers)


def _resolve_new_relic(environ: Mapping[str, str]) -> OtelDestination | None:
    key = _env(environ, "NEW_RELIC_LICENSE_KEY", "NEW_RELIC_API_KEY", "NR_LICENSE_KEY")
    if not key:
        return None
    headers: dict[str, str] = {"api-key": key}
    account = _env(environ, "NEW_RELIC_ACCOUNT_ID")
    if account:
        headers["x-newrelic-account-id"] = account
    endpoint = _drain_endpoint(
        environ,
        ("NEW_RELIC_OTEL_ENDPOINT", "NEWRELIC_OTEL_ENDPOINT"),
        "https://otlp.nr-data.net:4318/v1/traces",
    )
    return OtelDestination(name="new-relic", endpoint=endpoint, headers=headers)


NAMED_DRAINS: dict[str, Any] = {
    "braintrust": _resolve_braintrust,
    "arize": _resolve_arize,
    "signoz": _resolve_signoz,
    "langsmith": _resolve_langsmith,
    "langfuse": _resolve_langfuse,
    "weave": _resolve_weave,
    "galileo": _resolve_galileo,
    "datadog": _resolve_datadog,
    "honeycomb": _resolve_honeycomb,
    "new-relic": _resolve_new_relic,
}

_DRAIN_ALIASES = {
    "newrelic": "new-relic",
    "new_relic": "new-relic",
    "new-relic": "new-relic",
    "lang-chain": "langsmith",
    "langsmith": "langsmith",
    "langfuse": "langfuse",
    "wandb": "weave",
    "weave": "weave",
    "arize": "arize",
    "phoenix": "arize",
    "braintrust": "braintrust",
    "signoz": "signoz",
    "galileo": "galileo",
    "datadog": "datadog",
    "honeycomb": "honeycomb",
}


def named_drain_names() -> list[str]:
    """The supported named drain identifiers."""
    return list(NAMED_DRAINS)


def resolve_named_drains(environ: Mapping[str, str] | None = None) -> list[OtelDestination]:
    """Resolve named LLM-observability drains from their env keys.

    Missing required variables skip that drain. ``OTEL_DRAINS`` optionally
    restricts the set to a comma-separated list of drain names.
    """
    env = os.environ if environ is None else environ
    selected_raw = _env(env, "OTEL_DRAINS")
    if selected_raw:
        selected: set[str] = set()
        for raw in selected_raw.split(","):
            name = _DRAIN_ALIASES.get(raw.strip().lower(), raw.strip().lower())
            if name:
                selected.add(name)
    else:
        selected = set(NAMED_DRAINS)

    destinations: list[OtelDestination] = []
    for name, resolver in NAMED_DRAINS.items():
        if name not in selected:
            continue
        try:
            destination = resolver(env)
        except Exception:  # pragma: no cover - defensive
            logger.warning("otel_named_drain_resolution_failed drain=%s", name)
            continue
        if destination is not None:
            destinations.append(destination)
    return destinations


def resolve_otel_destinations(settings: Settings | None = None) -> list[OtelDestination]:
    """All configured OTLP destinations: generic collector plus named drains."""
    settings = settings or get_settings()
    if settings.otel_sdk_disabled:
        return []
    destinations: list[OtelDestination] = []
    base_headers = parse_otel_headers(settings.otel_exporter_otlp_headers)
    traces_headers = parse_otel_headers(settings.otel_exporter_otlp_traces_headers)
    headers = {**base_headers, **traces_headers}
    endpoint = settings.otel_exporter_otlp_traces_endpoint or settings.otel_exporter_otlp_endpoint
    if endpoint:
        destinations.append(
            OtelDestination(
                name="collector",
                endpoint=ensure_traces_endpoint(endpoint),
                headers=headers,
                service_name=settings.otel_service_name,
            )
        )
    for destination in resolve_named_drains():
        if destination.service_name is None and settings.otel_service_name:
            destination = OtelDestination(
                name=destination.name,
                endpoint=destination.endpoint,
                headers=destination.headers,
                service_name=settings.otel_service_name,
            )
        destinations.append(destination)
    validated: list[OtelDestination] = []
    from opengateway.outbound import validate_otlp_endpoint

    for destination in destinations:
        try:
            validate_otlp_endpoint(destination.endpoint, settings, allow_unresolved=True)
        except Exception as exc:
            logger.warning(
                "otel_destination_rejected destination=%s error=%s",
                destination.name,
                str(exc),
            )
            continue
        validated.append(destination)
    return validated


# Backwards-friendly aliases for callers/tests.
get_otel_destinations = resolve_otel_destinations
named_drains = resolve_named_drains


def _timeout_seconds(settings: Settings) -> float:
    raw: float | None = None
    if settings.otel_exporter_otlp_timeout_seconds is not None:
        raw = float(settings.otel_exporter_otlp_timeout_seconds)
    elif settings.otel_exporter_otlp_timeout is not None:
        raw = float(settings.otel_exporter_otlp_timeout) / 1000.0
    if raw is None or raw <= 0:
        raw = DEFAULT_EXPORT_TIMEOUT_SECONDS
    return min(max(raw, 0.05), MAX_EXPORT_TIMEOUT_SECONDS)


def _max_inflight(settings: Settings) -> int:
    try:
        value = int(settings.otel_max_inflight)
    except (TypeError, ValueError):
        value = DEFAULT_MAX_INFLIGHT
    return min(max(value, 1), MAX_INFLIGHT)


# ── OTLP payload construction ───────────────────────────────────────────────


def _attr_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple, set)):
        return {"arrayValue": {"values": [_attr_value(item) for item in value]}}
    if isinstance(value, Mapping):
        return {"stringValue": json.dumps(dict(value), default=str, separators=(",", ":"))}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for key, value in values.items():
        if value is None:
            continue
        result.append({"key": key, "value": _attr_value(value)})
    return result


def mask_secrets_in_text(value: str | None) -> str | None:
    """Mask key-like tokens in exported text before leaving the gateway."""
    if value is None:
        return None
    masked = _SECRET_TOKEN_RE.sub(lambda m: mask_key(m.group(0)) or "****", value)
    masked = _BEARER_RE.sub(lambda m: f"{m.group(1)}{mask_key(m.group(2)) or '****'}", masked)
    return masked


def _trace_id(request_id: str) -> str:
    return hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]


def _span_id(request_id: str, index: int, provider: str | None) -> str:
    seed = f"{request_id}:{index}:{provider or ''}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _start_and_end_ns(record: Mapping[str, Any]) -> tuple[int, int]:
    started = record.get("started_at")
    try:
        start_s = float(started) if started is not None else time_now()
    except (TypeError, ValueError):
        start_s = time_now()
    duration_ms = record.get("duration_ms")
    try:
        duration = float(duration_ms) if duration_ms is not None else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    duration = max(duration, 0.0)
    start_ns = int(start_s * 1_000_000_000)
    end_ns = start_ns + int(duration * 1_000_000)
    if end_ns < start_ns:
        end_ns = start_ns
    return start_ns, end_ns


def time_now() -> float:
    return datetime.now(UTC).timestamp()


def _genai_and_gateway_attrs(
    record: Mapping[str, Any],
    *,
    provider: str,
    model: str,
    outcome: str,
    error_code: str | None,
    attempt_index: int,
    attempt_count: int,
) -> dict[str, Any]:
    raw_tokens = record.get("tokens")
    tokens: Mapping[str, Any] = raw_tokens if isinstance(raw_tokens, Mapping) else {}
    prompt_tokens = _int_or_zero(record.get("prompt_tokens", tokens.get("prompt_tokens")))
    completion_tokens = _int_or_zero(
        record.get("completion_tokens", tokens.get("completion_tokens"))
    )
    total_tokens = _int_or_zero(record.get("total_tokens", tokens.get("total_tokens")))
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.system": provider,
        "gen_ai.provider.name": provider,
        "gen_ai.request.model": model,
        "gen_ai.response.model": model,
        "gen_ai.usage.input_tokens": prompt_tokens,
        "gen_ai.usage.output_tokens": completion_tokens,
        "gen_ai.usage.total_tokens": total_tokens,
        "gen_ai.request.stream": bool(record.get("stream")),
        "gateway.request_id": record.get("request_id"),
        "gateway.session_id": record.get("session_id"),
        "gateway.project": record.get("project"),
        "gateway.key_id": record.get("key_id"),
        "gateway.key_masked": record.get("key_masked"),
        "gateway.workspace": record.get("workspace"),
        "gateway.tags": list(record.get("tags") or []),
        "gateway.tool_names": list(record.get("tool_names") or []),
        "gateway.prompt_tokens": prompt_tokens,
        "gateway.completion_tokens": completion_tokens,
        "gateway.total_tokens": total_tokens,
        "gateway.duration_ms": record.get("duration_ms"),
        "gateway.finish_reason": record.get("finish_reason"),
        "gateway.cost_usd": record.get("cost_usd"),
        "gateway.attempt": attempt_index + 1,
        "gateway.attempt_count": attempt_count,
        "gateway.fallback_used": bool(record.get("fallback_used")),
        "gateway.primary_provider": record.get("primary_provider"),
        "gateway.outcome": outcome,
        "gateway.status_code": record.get("status_code"),
        "gateway.error_code": error_code or record.get("error_code"),
        "gateway.stream": bool(record.get("stream")),
        "gateway.source": record.get("source") or "gateway",
    }
    finish_reason = record.get("finish_reason")
    if isinstance(finish_reason, str) and finish_reason:
        attrs["gen_ai.response.finish_reasons"] = [finish_reason]
    if outcome != "success" and error_code:
        attrs["error.type"] = error_code
    if record.get("error_message") and outcome != "success":
        attrs["error.message"] = str(record.get("error_message"))[:400]
    # Text is exported only when the trace explicitly captured it and the
    # service allowed capture. Mask key-like tokens before export.
    if record.get("text_captured"):
        prompt_text = mask_secrets_in_text(_optional_text(record.get("prompt_text")))
        response_text = mask_secrets_in_text(_optional_text(record.get("response_text")))
        tool_text = mask_secrets_in_text(_optional_text(record.get("tool_text")))
        if prompt_text:
            attrs["gateway.prompt_text"] = prompt_text
            attrs["gen_ai.prompt"] = prompt_text
        if response_text:
            attrs["gateway.response_text"] = response_text
            attrs["gen_ai.completion"] = response_text
        if tool_text:
            attrs["gateway.tool_text"] = tool_text
    return attrs


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def _attempts_for_record(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("attempts")
    attempts = (
        [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []
    )
    if attempts:
        return attempts
    # Requests rejected before dispatch (routing/auth/budget errors) still
    # produce one span so the failure is visible to the collector.
    return [
        {
            "provider": record.get("provider"),
            "model": record.get("model"),
            "outcome": record.get("outcome") or "error",
            "duration_ms": record.get("duration_ms"),
            "error_code": record.get("error_code"),
            "error": record.get("error_message"),
        }
    ]


def trace_to_otlp_spans(
    record: Mapping[str, Any],
    *,
    service_name: str = "opengateway",
    service_version: str | None = None,
) -> list[dict[str, Any]]:
    """Convert one stored trace record into one OTLP span per attempt."""
    request_id = str(record.get("request_id") or "")
    if not request_id:
        request_id = f"req-{int(time_now() * 1_000_000)}"
    trace_id = _trace_id(request_id)
    attempts = _attempts_for_record(record)
    attempt_count = len(attempts)
    request_start_ns, request_end_ns = _start_and_end_ns(record)
    total_duration_ms = max(0.0, (request_end_ns - request_start_ns) / 1_000_000)
    model = str(record.get("model") or "unknown")
    default_provider = str(record.get("provider") or "unknown")
    spans: list[dict[str, Any]] = []
    offset_ms = 0.0

    for index, attempt in enumerate(attempts):
        provider = str(attempt.get("provider") or default_provider)
        attempt_model = str(attempt.get("model") or model)
        outcome = str(attempt.get("outcome") or record.get("outcome") or "error")
        error_code_raw = attempt.get("error_code")
        error_code = str(error_code_raw) if error_code_raw else None
        if outcome != "success" and not error_code:
            error_code = str(record.get("error_code") or "upstream_error")
        raw_duration = attempt.get("duration_ms")
        try:
            attempt_duration = (
                float(raw_duration)
                if raw_duration is not None
                else (total_duration_ms if attempt_count == 1 else 0.0)
            )
        except (TypeError, ValueError):
            attempt_duration = total_duration_ms if attempt_count == 1 else 0.0
        attempt_duration = max(attempt_duration, 0.0)
        if attempt_count == 1:
            start_ns = request_start_ns
            end_ns = max(request_end_ns, request_start_ns)
        else:
            start_ns = request_start_ns + int(offset_ms * 1_000_000)
            end_ns = start_ns + int(attempt_duration * 1_000_000)
            offset_ms += attempt_duration
        span_id = _span_id(request_id, index, provider)
        attrs = _genai_and_gateway_attrs(
            record,
            provider=provider,
            model=attempt_model,
            outcome=outcome,
            error_code=error_code,
            attempt_index=index,
            attempt_count=attempt_count,
        )
        events: list[dict[str, Any]] = []
        event_time = start_ns
        attempt_event_attrs: dict[str, Any] = {
            "gateway.request_id": request_id,
            "gateway.attempt": index + 1,
            "gateway.provider": provider,
            "gateway.model": attempt_model,
            "gateway.outcome": outcome,
        }
        if error_code:
            attempt_event_attrs["error.type"] = error_code
        events.append(
            {
                "timeUnixNano": str(event_time),
                "name": "routing.attempt",
                "attributes": _attributes(attempt_event_attrs),
            }
        )
        if index > 0:
            events.append(
                {
                    "timeUnixNano": str(event_time),
                    "name": "routing.fallback",
                    "attributes": _attributes(
                        {
                            "gateway.request_id": request_id,
                            "gateway.from_provider": str(
                                attempts[index - 1].get("provider") or default_provider
                            ),
                            "gateway.to_provider": provider,
                            "gateway.attempt": index + 1,
                        }
                    ),
                }
            )
        if outcome != "success":
            events.append(
                {
                    "timeUnixNano": str(end_ns),
                    "name": "routing.error",
                    "attributes": _attributes(
                        {
                            "gateway.request_id": request_id,
                            "gateway.provider": provider,
                            "error.type": error_code or "upstream_error",
                        }
                    ),
                }
            )
        status: dict[str, Any] = {"code": 1}
        if outcome != "success":
            status = {
                "code": 2,
                "message": error_code or str(attempt.get("error") or "error"),
            }
        attrs["gateway.attempt"] = index + 1
        spans.append(
            {
                "traceId": trace_id,
                "spanId": span_id,
                "name": f"llm {provider}/{attempt_model}",
                "kind": 3,  # SPAN_KIND_CLIENT
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(end_ns),
                "attributes": _attributes(attrs),
                "events": events,
                "status": status,
            }
        )
    return spans


def build_otlp_payload(
    record: Mapping[str, Any],
    *,
    service_name: str | None = None,
    service_version: str | None = None,
) -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ``ExportTraceServiceRequest`` for one trace."""
    settings = get_settings()
    resource_attrs: dict[str, Any] = {
        "service.name": service_name or settings.otel_service_name,
        "service.version": service_version or settings.app_version,
        "telemetry.sdk.name": "opengateway",
        "telemetry.sdk.language": "python",
        "telemetry.sdk.version": settings.app_version,
    }
    spans = trace_to_otlp_spans(
        record,
        service_name=str(resource_attrs["service.name"]),
        service_version=str(resource_attrs["service.version"]),
    )
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attributes(resource_attrs)},
                "scopeSpans": [
                    {
                        "scope": {
                            "name": "opengateway.traces",
                            "version": settings.app_version,
                        },
                        "spans": spans,
                    }
                ],
            }
        ]
    }


# ── Non-blocking exporter ───────────────────────────────────────────────────


class OtelExporter:
    """Bounded, best-effort OTLP/HTTP exporter.

    A semaphore-style in-flight counter gates work before submission. When
    the cap is reached (or the timeout expires), traces are dropped and
    logged instead of delaying the request path.
    """

    def __init__(self, *, max_inflight: int = DEFAULT_MAX_INFLIGHT, timeout: float = 10.0) -> None:
        self.max_inflight = min(max(int(max_inflight), 1), MAX_INFLIGHT)
        self.timeout = min(max(float(timeout), 0.05), MAX_EXPORT_TIMEOUT_SECONDS)
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._active = 0
        self._futures: set[Future[None]] = set()
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_inflight,
            thread_name_prefix="opengateway-otel",
        )
        self._dropped = 0
        self._sent = 0
        self._failed = 0

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._active

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "in_flight": self._active,
                "max_inflight": self.max_inflight,
                "dropped": self._dropped,
                "sent": self._sent,
                "failed": self._failed,
            }

    def submit(
        self,
        record: Mapping[str, Any],
        destinations: list[OtelDestination],
    ) -> int:
        """Queue a trace for each destination. Returns submitted task count."""
        if not destinations:
            return 0
        payloads: dict[str, bytes] = {}
        submitted = 0
        for destination in destinations:
            service_name = destination.service_name
            cache_key = service_name or ""
            body = payloads.get(cache_key)
            if body is None:
                try:
                    payload = build_otlp_payload(record, service_name=service_name)
                    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
                except Exception as exc:  # pragma: no cover - defensive
                    self._record_failure()
                    logger.warning(
                        "otel_payload_build_failed destination=%s error_type=%s",
                        destination.name,
                        type(exc).__name__,
                    )
                    continue
                payloads[cache_key] = body
            with self._lock:
                if self._active >= self.max_inflight:
                    self._dropped += 1
                    logger.warning(
                        "otel_export_dropped destination=%s reason=inflight_limit",
                        destination.name,
                    )
                    continue
                self._active += 1
            try:
                future = self._executor.submit(self._send, destination, body)
            except RuntimeError:
                with self._condition:
                    self._active -= 1
                    self._dropped += 1
                    self._condition.notify_all()
                logger.warning(
                    "otel_export_dropped destination=%s reason=executor_closed",
                    destination.name,
                )
                continue
            with self._lock:
                self._futures.add(future)
            future.add_done_callback(self._forget_future)
            submitted += 1
        return submitted

    def _forget_future(self, future: Future[None]) -> None:
        with self._lock:
            self._futures.discard(future)

    def _record_failure(self) -> None:
        with self._lock:
            self._failed += 1

    def _send(self, destination: OtelDestination, body: bytes) -> None:
        try:
            from opengateway.outbound import validate_otlp_endpoint

            target = validate_otlp_endpoint(destination.endpoint)
            headers = {
                "Content-Type": "application/json",
                "Host": target.host_header,
                **destination.headers,
            }
            extensions: dict[str, Any] = {}
            if target.pin and target.https:
                extensions["sni_hostname"] = target.host
            request_url = target.pinned_url if target.pin else target.url
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(
                    request_url,
                    content=body,
                    headers=headers,
                    extensions=extensions or None,
                )
            if response.status_code >= 400:
                self._record_failure()
                logger.warning(
                    "otel_export_failed destination=%s status=%s",
                    destination.name,
                    response.status_code,
                )
            else:
                with self._lock:
                    self._sent += 1
        except Exception as exc:
            self._record_failure()
            logger.warning(
                "otel_export_failed destination=%s error_type=%s",
                destination.name,
                type(exc).__name__,
            )
        finally:
            with self._condition:
                self._active = max(0, self._active - 1)
                self._condition.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for in-flight tasks to finish. Used by tests and shutdown."""
        deadline = time_now() + max(timeout, 0.0)
        with self._condition:
            while self._active > 0:
                remaining = deadline - time_now()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=min(remaining, 0.1))
            return True

    def close(self, *, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)


_exporter_lock = threading.Lock()
_exporter: OtelExporter | None = None
_exporter_key: tuple[int, float] | None = None


def _get_exporter(settings: Settings) -> OtelExporter:
    global _exporter, _exporter_key
    key = (_max_inflight(settings), _timeout_seconds(settings))
    with _exporter_lock:
        if _exporter is None or _exporter_key != key:
            old = _exporter
            if old is not None:
                old.close(wait=False)
            _exporter = OtelExporter(max_inflight=key[0], timeout=key[1])
            _exporter_key = key
        return _exporter


def reset_otel_exporter() -> None:
    """Drop the exporter (used by tests and between settings changes)."""
    global _exporter, _exporter_key
    with _exporter_lock:
        if _exporter is not None:
            _exporter.close(wait=False)
        _exporter = None
        _exporter_key = None


def flush_otel_exports(timeout: float = 5.0) -> bool:
    """Wait for queued exports to finish; returns False on timeout."""
    with _exporter_lock:
        exporter = _exporter
    if exporter is None:
        return True
    return exporter.flush(timeout=timeout)


def otel_export_stats() -> dict[str, Any]:
    with _exporter_lock:
        exporter = _exporter
    if exporter is None:
        return {
            "in_flight": 0,
            "max_inflight": _max_inflight(get_settings()),
            "dropped": 0,
            "sent": 0,
            "failed": 0,
        }
    return exporter.stats()


def export_trace(record: Mapping[str, Any], *, settings: Settings | None = None) -> bool:
    """Submit one trace for export. Never raises; returns True if queued."""
    try:
        settings = settings or get_settings()
        if not recording_enabled(settings):
            return False
        if settings.otel_sdk_disabled:
            return False
        destinations = resolve_otel_destinations(settings)
        if not destinations:
            return False
        exporter = _get_exporter(settings)
        return exporter.submit(record, destinations) > 0
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("otel_export_submit_failed error_type=%s", type(exc).__name__)
        return False


def otel_status(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    try:
        destinations = resolve_otel_destinations(settings)
    except Exception:  # pragma: no cover - defensive
        destinations = []
    stats = otel_export_stats()
    return {
        "enabled": bool(destinations)
        and not settings.otel_sdk_disabled
        and recording_enabled(settings),
        "sdk_disabled": bool(settings.otel_sdk_disabled),
        "service_name": settings.otel_service_name,
        "timeout_seconds": _timeout_seconds(settings),
        "max_inflight": _max_inflight(settings),
        "destinations": [destination.public_dict() for destination in destinations],
        "dropped": stats.get("dropped", 0),
        "sent": stats.get("sent", 0),
        "failed": stats.get("failed", 0),
        "in_flight": stats.get("in_flight", 0),
    }
