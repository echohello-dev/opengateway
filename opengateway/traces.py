"""Privacy-first per-request trace store (ADR-010, issue #141).

Metadata is recorded by default for authenticated requests. Prompt,
response and tool text is captured only when the gateway enables it
(``TRACE_CAPTURE_TEXT=true``) *and* the request opts in with
``x-og-trace-text: true``. A request may opt out of all recording, text
included, with ``x-og-trace: false``. ``TRACE_ENABLED`` is a global kill
switch; when set it pins recording so the runtime dashboard toggle is
refused.

Storage defaults to an embedded SQLite file and switches to Postgres
when ``DATABASE_URL`` is configured (or ``TRACE_STORE=postgres``).
Storage failures are logged and reflected in observability status as
``degraded``; they never fail a model request.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from opengateway.async_utils import run_sync
from opengateway.config import Settings, get_settings
from opengateway.errors import to_gateway_error

logger = logging.getLogger("opengateway.traces")

TRACE_OPT_OUT_HEADER = "x-og-trace"
TRACE_TEXT_HEADER = "x-og-trace-text"
TRACE_SESSION_HEADER = "x-og-session-id"
TRACE_PROJECT_HEADER = "x-og-project"
TRACE_TAGS_HEADER = "x-og-tags"

DEFAULT_SQLITE_PATH = ".opengateway/traces.sqlite3"
DEFAULT_RETENTION_DAYS = 30.0
DEFAULT_RETENTION_BYTES = 512 * 1024 * 1024

_TEXT_FIELDS = ("prompt_text", "response_text", "tool_text")


# ── Runtime state (per replica) ─────────────────────────────────────────────


_state_lock = threading.Lock()
_runtime_recording = True
_runtime_recording_loaded = False
_runtime_recording_refreshed = 0.0
_degraded = False
_last_error: str | None = None
_last_sweep_monotonic = 0.0
_store_lock = threading.Lock()
_store: TraceStore | None = None
_store_key: tuple[Any, ...] | None = None


def reset_observability_state() -> None:
    """Reset runtime toggle and health state. Used by tests."""
    global _runtime_recording, _runtime_recording_loaded, _runtime_recording_refreshed
    global _degraded, _last_error, _last_sweep_monotonic
    with _state_lock:
        _runtime_recording = True
        _runtime_recording_loaded = False
        _runtime_recording_refreshed = 0.0
        _degraded = False
        _last_error = None
        _last_sweep_monotonic = 0.0


def recording_pinned(settings: Settings | None = None) -> bool:
    """True when ``TRACE_ENABLED`` was explicitly set in the environment."""
    settings = settings or get_settings()
    return settings.trace_enabled is not None


def recording_enabled(settings: Settings | None = None) -> bool:
    """Effective recording switch (env pin wins over dashboard toggle)."""
    settings = settings or get_settings()
    if settings.trace_enabled is not None:
        return bool(settings.trace_enabled)
    global _runtime_recording, _runtime_recording_loaded, _runtime_recording_refreshed
    refresh_after = max(0.0, float(getattr(settings, "trace_recording_refresh_seconds", 1.0)))
    now = time.monotonic()
    should_refresh = False
    with _state_lock:
        if (
            not _runtime_recording_loaded
            or refresh_after <= 0.0
            or now - _runtime_recording_refreshed >= refresh_after
        ):
            should_refresh = True
            _runtime_recording_refreshed = now
    if should_refresh:
        try:
            store = get_trace_store(settings)
            getter = getattr(store, "get_runtime_flag", None)
            if callable(getter):
                raw = getter("recording")
                if raw is not None:
                    with _state_lock:
                        _runtime_recording = str(raw).lower() not in {"false", "0", "off", "no"}
                with _state_lock:
                    _runtime_recording_loaded = True
            else:
                with _state_lock:
                    _runtime_recording_loaded = True
        except Exception:
            # Store failures should not disable recording silently; keep the
            # last known local value (or default true) and let health record it.
            with _state_lock:
                _runtime_recording_loaded = True
    with _state_lock:
        return _runtime_recording


def set_runtime_recording(enabled: bool, settings: Settings | None = None) -> bool:
    """Set the dashboard toggle. Returns False when env has pinned it."""
    settings = settings or get_settings()
    if recording_pinned(settings):
        return False
    global _runtime_recording, _runtime_recording_loaded, _runtime_recording_refreshed
    value = bool(enabled)
    with _state_lock:
        _runtime_recording = value
        _runtime_recording_loaded = True
        _runtime_recording_refreshed = time.monotonic()
    try:
        store = get_trace_store(settings)
        setter = getattr(store, "set_runtime_flag", None)
        if callable(setter):
            setter("recording", "true" if value else "false")
    except Exception as exc:
        logger.warning("trace_runtime_toggle_persist_failed error_type=%s", type(exc).__name__)
    return True


def _mark_degraded(exc: BaseException) -> None:
    global _degraded, _last_error
    with _state_lock:
        _degraded = True
        logger.warning(
            "trace_store_failed error_type=%s detail=%s",
            type(exc).__name__,
            exc,
        )
        _last_error = type(exc).__name__


def _mark_ok() -> None:
    global _degraded, _last_error
    with _state_lock:
        _degraded = False
        _last_error = None


def _is_degraded() -> bool:
    with _state_lock:
        return _degraded


def _last_error_value() -> str | None:
    with _state_lock:
        return _last_error


# ── Header parsing and masking ──────────────────────────────────────────────


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"true", "1", "yes", "on"}


def _falsy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"false", "0", "no", "off"}


def _clean_header(value: str | None, *, limit: int = 256) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:limit]


@dataclass(frozen=True, slots=True)
class TraceOptions:
    enabled: bool
    capture_text: bool
    session_id: str | None
    project: str | None
    tags: list[str]


def parse_trace_options(headers: Mapping[str, str]) -> TraceOptions:
    """Parse trace control headers. Keys are expected lowercase."""
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    enabled = not _falsy(lower.get(TRACE_OPT_OUT_HEADER))
    capture_text = _truthy(lower.get(TRACE_TEXT_HEADER))
    raw_tags = lower.get(TRACE_TAGS_HEADER) or ""
    tags: list[str] = []
    for raw in raw_tags.split(","):
        tag = raw.strip()
        if tag and tag not in tags:
            tags.append(tag[:64])
        if len(tags) >= 32:
            break
    return TraceOptions(
        enabled=enabled,
        capture_text=capture_text,
        session_id=_clean_header(lower.get(TRACE_SESSION_HEADER)),
        project=_clean_header(lower.get(TRACE_PROJECT_HEADER)),
        tags=tags,
    )


def mask_key(value: str | None) -> str | None:
    """Mask an authenticating key so the raw secret is never stored."""
    if not value:
        return None
    raw = value.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return None
    if len(raw) <= 8:
        return "****"
    return f"{raw[:6]}...{raw[-4:]}"


def provider_name(module: str | None) -> str | None:
    """Short provider name for trace metadata."""
    if not module:
        return None
    prefix = "opengateway.providers."
    if module.startswith(prefix):
        return module[len(prefix) :]
    return module


def request_id_from_state(request: Any) -> str:
    """Read the request id attached by ``RequestIdMiddleware`` or a header."""
    state = getattr(request, "state", None)
    request_id = getattr(state, "request_id", None)
    if isinstance(request_id, str) and request_id:
        return request_id
    header = request.headers.get("x-request-id")
    if header:
        return str(header)
    return f"req-{time.perf_counter_ns()}"


# ── Record construction helpers ─────────────────────────────────────────────


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def extract_tool_names(body: Mapping[str, Any]) -> list[str]:
    """Collect declared tool/function names from a request body."""
    names: list[str] = []
    tools = body.get("tools")
    if isinstance(tools, list):
        for item in tools:
            if not isinstance(item, Mapping):
                continue
            name: Any = None
            function = item.get("function")
            if isinstance(function, Mapping):
                name = function.get("name")
            if not isinstance(name, str):
                name = item.get("name")
            if isinstance(name, str) and name and name not in names:
                names.append(name)
    functions = body.get("functions")
    if isinstance(functions, list):
        for item in functions:
            if isinstance(item, Mapping):
                name = item.get("name")
                if isinstance(name, str) and name and name not in names:
                    names.append(name)
    return names


def compute_cost_usd(route: Any, usage: Mapping[str, Any]) -> float:
    """Compute USD cost from a route's per-1k prices and usage tokens."""
    if route is None:
        return 0.0
    input_price = float(getattr(route, "input_price_per_1k", 0.0) or 0.0)
    output_price = float(getattr(route, "output_price_per_1k", 0.0) or 0.0)
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    try:
        p = int(prompt) if prompt is not None else None
    except (TypeError, ValueError):
        p = None
    try:
        c = int(completion) if completion is not None else None
    except (TypeError, ValueError):
        c = None
    if p is None and c is None:
        try:
            t = int(total) if total is not None else 0
        except (TypeError, ValueError):
            t = 0
        p = 0
        c = t
    p = p or 0
    c = c or 0
    return round((p / 1000.0) * input_price + (c / 1000.0) * output_price, 8)


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _truncate(value: str, limit: int = 400) -> str:
    return value if len(value) <= limit else value[:limit] + "..."


def _response_text(result: Mapping[str, Any] | None) -> str | None:
    if not isinstance(result, Mapping):
        return None
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts) or None
    return None


def _response_tool_text(result: Mapping[str, Any] | None) -> str | None:
    if not isinstance(result, Mapping):
        return None
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None
    tool_calls = message.get("tool_calls")
    if tool_calls:
        return _json_text(tool_calls)
    return None


def _response_finish_reason(result: Mapping[str, Any] | None) -> str | None:
    if not isinstance(result, Mapping):
        return None
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    reason = first.get("finish_reason")
    return reason if isinstance(reason, str) and reason else None


def _stream_chunk_parts(chunk: str) -> tuple[Mapping[str, Any] | None, str | None, Any]:
    """Return ``(parsed, delta_content, delta_tool_calls)`` for a chunk."""
    if not chunk:
        return None, None, None
    try:
        parsed = json.loads(chunk)
    except (json.JSONDecodeError, TypeError):
        return None, None, None
    if not isinstance(parsed, Mapping):
        return None, None, None
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        return parsed, None, None
    first = choices[0]
    if not isinstance(first, Mapping):
        return parsed, None, None
    delta = first.get("delta")
    if not isinstance(delta, Mapping):
        return parsed, None, None
    content = delta.get("content")
    tool_calls = delta.get("tool_calls")
    return parsed, content if isinstance(content, str) else None, tool_calls


def extract_usage(chunk: str) -> Mapping[str, Any] | None:
    parsed, _content, _tools = _stream_chunk_parts(chunk)
    if parsed is None:
        return None
    usage = parsed.get("usage")
    if isinstance(usage, Mapping) and usage:
        return usage
    return None


# ── Trace context ───────────────────────────────────────────────────────────


class TraceContext:
    """Mutable per-request trace accumulator.

    Create after authentication. Call :meth:`take_request` once the body
    is parsed, feed stream chunks to :meth:`capture_stream_chunk`, then
    finish with one of ``finish_*`` and call :meth:`submit`. Every
    method is exception-safe: building or writing a trace must never
    fail the model request.
    """

    def __init__(
        self,
        *,
        request_id: str,
        headers: Mapping[str, str],
        key_id: str,
        authorization: str | None,
        workspace: str | None = None,
    ) -> None:
        self.request_id = request_id
        self._started_wall = time.time()
        self._started_perf = time.perf_counter()
        self._options = parse_trace_options(headers)
        settings = get_settings()
        self._active = self._options.enabled and recording_enabled(settings)
        self._capture_text = (
            self._active and self._options.capture_text and bool(settings.trace_capture_text)
        )
        self._submitted = False
        self._finished = False
        self._stream_content: list[str] = []
        self._stream_tool_calls: list[Any] = []
        self._stream_finish_reason: str | None = None
        self._usage: dict[str, int] = {}
        self.attempts: list[dict[str, Any]] = []
        self.record: dict[str, Any] = {
            "_store_key": (f"trace:{workspace or '-'}:{key_id}:{secrets.token_hex(16)}"),
            "request_id": request_id,
            "timestamp": datetime.fromtimestamp(self._started_wall, UTC).isoformat(),
            "started_at": self._started_wall,
            "completed_at": None,
            "model": None,
            "provider": None,
            "primary_provider": None,
            "fallback_used": False,
            "key_id": key_id,
            "key_masked": mask_key(authorization),
            "workspace": workspace,
            "session_id": self._options.session_id,
            "project": self._options.project,
            "tags": list(self._options.tags),
            "stream": False,
            "status_code": None,
            "outcome": "pending",
            "error_code": None,
            "error_message": None,
            "finish_reason": None,
            "duration_ms": None,
            "timings": {},
            "tokens": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "tool_names": [],
            "attempts": self.attempts,
            "guardrails": [],
            "text_captured": self._capture_text,
            "prompt_text": None,
            "response_text": None,
            "tool_text": None,
        }

    @property
    def active(self) -> bool:
        return self._active

    @property
    def capture_text(self) -> bool:
        return self._capture_text

    def take_request(self, body: Mapping[str, Any] | None) -> None:
        if not self._active or not isinstance(body, Mapping):
            return
        try:
            model = body.get("model")
            if isinstance(model, str):
                self.record["model"] = model
            stream = body.get("stream")
            self.record["stream"] = stream is True or str(stream).lower() == "true"
            self.record["tool_names"] = extract_tool_names(body)
            if not self._capture_text:
                return
            messages = body.get("messages")
            if messages is not None:
                self.record["prompt_text"] = _json_text(messages)
            tools = body.get("tools")
            if tools is None:
                tools = body.get("functions")
            if tools is not None:
                self.record["tool_text"] = _json_text(tools)
        except Exception:  # pragma: no cover - defensive
            logger.debug("trace request metadata capture failed", exc_info=True)

    def record_guardrails(self, findings: list[Mapping[str, Any]]) -> None:
        if not self._active or not findings:
            return
        try:
            existing = self.record.setdefault("guardrails", [])
            for finding in findings:
                item = {
                    "rule_id": finding.get("rule_id"),
                    "plugin": finding.get("plugin"),
                    "stage": finding.get("stage"),
                    "mode": finding.get("mode"),
                    "action": finding.get("action"),
                }
                if finding.get("detail") is not None:
                    item["detail"] = finding.get("detail")
                if item not in existing:
                    existing.append(item)
        except Exception:  # pragma: no cover - defensive
            logger.debug("trace guardrail capture failed", exc_info=True)

    def capture_stream_chunk(self, chunk: str) -> None:
        if not self._active:
            return
        try:
            parsed, content, tool_calls = _stream_chunk_parts(chunk)
            if parsed is not None:
                usage = parsed.get("usage")
                if isinstance(usage, Mapping) and usage:
                    self._merge_usage(usage)
                choices = parsed.get("choices")
                if isinstance(choices, list) and choices:
                    first = choices[0]
                    if isinstance(first, Mapping):
                        finish = first.get("finish_reason")
                        if isinstance(finish, str) and finish:
                            self._stream_finish_reason = finish
            if not self._capture_text:
                return
            if content:
                self._stream_content.append(content)
            if tool_calls:
                if isinstance(tool_calls, list):
                    self._stream_tool_calls.extend(tool_calls)
                else:
                    self._stream_tool_calls.append(tool_calls)
        except Exception:  # pragma: no cover - defensive
            logger.debug("trace stream capture failed", exc_info=True)

    def _merge_usage(self, usage: Mapping[str, Any]) -> None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if value is None:
                continue
            try:
                self._usage[key] = int(value)
            except (TypeError, ValueError):
                continue

    def _common_finish(
        self,
        *,
        outcome: str,
        status_code: int | None,
        usage: Mapping[str, Any] | None,
        route: Any,
        provider: str | None,
        primary_provider: str | None,
        error_code: str | None,
        error_message: str | None,
        finish_reason: str | None = None,
    ) -> None:
        if not self._active or self._finished:
            return
        self._finished = True
        try:
            if usage:
                self._merge_usage(usage)
            if not self._usage and (self._stream_content or self._stream_tool_calls):
                # No usage block; leave zero rather than guessing.
                pass
            record = self.record
            record["outcome"] = outcome
            record["status_code"] = status_code
            record["error_code"] = error_code
            record["error_message"] = error_message
            record["provider"] = provider
            record["primary_provider"] = primary_provider
            if finish_reason is not None:
                record["finish_reason"] = finish_reason
            record["fallback_used"] = bool(
                provider and primary_provider and provider != primary_provider
            )
            record["completed_at"] = _iso_now()
            duration_ms = round((time.perf_counter() - self._started_perf) * 1000.0, 3)
            record["duration_ms"] = duration_ms
            record["timings"] = {
                "started_at": record["timestamp"],
                "completed_at": record["completed_at"],
                "duration_ms": duration_ms,
                "attempts": [
                    {
                        "provider": a.get("provider"),
                        "duration_ms": a.get("duration_ms"),
                        "outcome": a.get("outcome"),
                    }
                    for a in self.attempts
                ],
            }
            prompt = int(self._usage.get("prompt_tokens", 0) or 0)
            completion = int(self._usage.get("completion_tokens", 0) or 0)
            total = int(self._usage.get("total_tokens", 0) or 0)
            if total <= 0 and (prompt or completion):
                total = prompt + completion
            record["prompt_tokens"] = prompt
            record["completion_tokens"] = completion
            record["total_tokens"] = total
            record["tokens"] = {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
            }
            record["cost_usd"] = compute_cost_usd(
                route,
                {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": total,
                },
            )
            record["attempts"] = list(self.attempts)
            if self._capture_text:
                if self._stream_content and not record.get("response_text"):
                    record["response_text"] = "".join(self._stream_content)
                if self._stream_tool_calls and not record.get("tool_text"):
                    record["tool_text"] = _json_text(self._stream_tool_calls)
        except Exception:  # pragma: no cover - defensive
            logger.debug("trace finish failed", exc_info=True)

    def finish_success(
        self,
        *,
        result: Mapping[str, Any] | None = None,
        route: Any = None,
        provider: str | None = None,
        primary_provider: str | None = None,
        usage: Mapping[str, Any] | None = None,
        stream: bool = False,
    ) -> None:
        if not self._active or self._finished:
            return
        merged_usage: dict[str, Any] = {}
        if isinstance(result, Mapping):
            result_usage = result.get("usage")
            if isinstance(result_usage, Mapping):
                merged_usage.update(result_usage)
        if usage:
            merged_usage.update(usage)
        if self._capture_text and isinstance(result, Mapping):
            text = _response_text(result)
            if text is not None:
                self.record["response_text"] = text
            tool_text = _response_tool_text(result)
            if tool_text is not None:
                self.record["tool_text"] = tool_text
        if stream:
            self.record["stream"] = True
        finish_reason = _response_finish_reason(result)
        if finish_reason is None:
            finish_reason = self._stream_finish_reason
        self._common_finish(
            outcome="success",
            status_code=200,
            usage=merged_usage,
            route=route,
            provider=self._derive_provider(provider),
            primary_provider=primary_provider,
            error_code=None,
            error_message=None,
            finish_reason=finish_reason,
        )

    def finish_error(
        self,
        exc: BaseException | None = None,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        route: Any = None,
        provider: str | None = None,
        primary_provider: str | None = None,
        usage: Mapping[str, Any] | None = None,
    ) -> None:
        if not self._active or self._finished:
            return
        if exc is not None:
            error = to_gateway_error(exc)
            if error_code is None:
                error_code = error.code
            if status_code is None:
                status_code = error.status
            if error_message is None:
                error_message = error.message
        self._common_finish(
            outcome="error",
            status_code=status_code,
            usage=usage,
            route=route,
            provider=self._derive_provider(provider),
            primary_provider=primary_provider,
            error_code=error_code or "internal_error",
            error_message=_truncate(error_message or "") or None,
        )

    def finish_cancelled(
        self,
        *,
        status_code: int = 499,
        usage: Mapping[str, Any] | None = None,
        route: Any = None,
        provider: str | None = None,
    ) -> None:
        if not self._active or self._finished:
            return
        self._common_finish(
            outcome="cancelled",
            status_code=status_code,
            usage=usage,
            route=route,
            provider=self._derive_provider(provider),
            primary_provider=self.record.get("primary_provider"),
            error_code=None,
            error_message="client disconnected",
        )

    def _derive_provider(self, explicit: str | None) -> str | None:
        if explicit:
            return provider_name(explicit)
        for attempt in reversed(self.attempts):
            if attempt.get("outcome") == "success":
                provider = attempt.get("provider")
                return str(provider) if provider else None
        if self.attempts:
            provider = self.attempts[-1].get("provider")
            return str(provider) if provider else None
        return None

    def submit(self) -> bool:
        """Persist the trace. Never raises; storage failure marks degraded."""
        if not self._active or self._submitted:
            return False
        self._submitted = True
        try:
            record = dict(self.record)
            record["attempts"] = list(self.attempts)
            if not self._finished:
                # Defensive: submit a pending trace as an error rather than
                # dropping it unexpectedly.
                self._finished = True
                record["outcome"] = "error"
                record["error_code"] = "internal_error"
            return record_trace(record)
        except Exception as exc:  # pragma: no cover - defensive
            _mark_degraded(exc)
            logger.warning("trace_submit_failed error_type=%s", type(exc).__name__)
            return False


def new_trace(
    *,
    request_id: str,
    headers: Mapping[str, str],
    key_id: str,
    authorization: str | None,
    workspace: str | None = None,
) -> TraceContext:
    return TraceContext(
        request_id=request_id,
        headers=headers,
        key_id=key_id,
        authorization=authorization,
        workspace=workspace,
    )


# ── Stores ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    max_age_days: float = DEFAULT_RETENTION_DAYS
    max_bytes: int = DEFAULT_RETENTION_BYTES
    max_count: int | None = None

    @property
    def max_age_seconds(self) -> float:
        return max(0.0, float(self.max_age_days)) * 86400.0


class TraceStore(Protocol):
    kind: str

    def insert(self, record: Mapping[str, Any]) -> None: ...

    def get(self, request_id: str) -> dict[str, Any] | None: ...

    def list_recent(
        self,
        *,
        limit: int = 50,
        session_id: str | None = None,
        project: str | None = None,
        model: str | None = None,
        outcome: str | None = None,
        status_code: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def list_by_session(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]: ...

    def sweep(self, now: float | None = None) -> int: ...

    def close(self) -> None: ...


def _summary(record: Mapping[str, Any]) -> dict[str, Any]:
    summary = dict(record)
    for field in _TEXT_FIELDS:
        summary.pop(field, None)
    summary["has_text"] = bool(record.get("text_captured"))
    return summary


def _serialise(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)


class SQLiteTraceStore:
    """Embedded SQLite trace store. Per-replica unless the file is shared."""

    kind = "sqlite"

    def __init__(self, path: str, retention: RetentionPolicy | None = None) -> None:
        from opengateway.secure_storage import secure_sqlite_connection
        from opengateway.storage_permissions import prepare_private_sqlite_path

        self.path = path
        self.retention = retention or RetentionPolicy()
        prepare_private_sqlite_path(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            path,
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(_SQLITE_SCHEMA)
            self._conn.execute(_SQLITE_INDEX_TS)
            self._conn.execute(_SQLITE_INDEX_SESSION)
            self._conn.execute(_SQLITE_INDEX_REQUEST)
            self._conn.execute(_SQLITE_RUNTIME_SCHEMA)
            if path != ":memory:":
                secure_sqlite_connection(path)

    def get_runtime_flag(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM trace_runtime_settings WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_runtime_flag(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trace_runtime_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def insert(self, record: Mapping[str, Any]) -> None:
        stored = {key: value for key, value in record.items() if not key.startswith("_")}
        payload = _serialise(stored)
        request_id = str(record.get("_store_key") or record.get("request_id") or "")
        if not request_id:
            raise ValueError("trace record missing request_id")
        created_at = float(record.get("created_at") or record.get("started_at") or time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO traces
                (request_id, created_at, session_id, project, model, provider,
                 key_id, status_code, error_code, outcome, bytes, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    created_at,
                    record.get("session_id"),
                    record.get("project"),
                    record.get("model"),
                    record.get("provider"),
                    record.get("key_id"),
                    record.get("status_code"),
                    record.get("error_code"),
                    record.get("outcome"),
                    len(payload.encode("utf-8")),
                    payload,
                ),
            )

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM traces WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                row = self._conn.execute(
                    """
                    SELECT payload FROM traces
                    WHERE json_extract(payload, '$.request_id') = ?
                    ORDER BY created_at DESC, rowid DESC LIMIT 1
                    """,
                    (request_id,),
                ).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["payload"]))

    def list_recent(
        self,
        *,
        limit: int = 50,
        session_id: str | None = None,
        project: str | None = None,
        model: str | None = None,
        outcome: str | None = None,
        status_code: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("session_id", session_id),
            ("project", project),
            ("model", model),
            ("outcome", outcome),
            ("status_code", status_code),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT payload FROM traces {where} ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [_summary(json.loads(row["payload"])) for row in rows]

    def list_by_session(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        return self.list_recent(limit=limit, session_id=session_id)

    def sweep(self, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        deleted = 0
        policy = self.retention
        with self._lock:
            conn = self._conn
            if policy.max_age_days > 0:
                cutoff = now - policy.max_age_seconds
                cur = conn.execute("DELETE FROM traces WHERE created_at < ?", (cutoff,))
                deleted += max(cur.rowcount, 0)
            if policy.max_count is not None:
                max_count = max(0, int(policy.max_count))
                cur = conn.execute(
                    """
                    DELETE FROM traces WHERE request_id IN (
                        SELECT request_id FROM traces
                        ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (max_count,),
                )
                deleted += max(cur.rowcount, 0)
            if policy.max_bytes > 0:
                rows = conn.execute(
                    "SELECT request_id, bytes FROM traces ORDER BY created_at ASC, rowid ASC"
                ).fetchall()
                total = sum(int(row["bytes"]) for row in rows)
                to_delete: list[str] = []
                for row in rows:
                    if total <= policy.max_bytes:
                        break
                    to_delete.append(str(row["request_id"]))
                    total -= int(row["bytes"])
                if to_delete:
                    conn.executemany(
                        "DELETE FROM traces WHERE request_id = ?",
                        [(rid,) for rid in to_delete],
                    )
                    deleted += len(to_delete)
        return deleted

    def stats(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(bytes), 0) AS bytes FROM traces"
            ).fetchone()
        return {"count": int(row["count"]), "bytes": int(row["bytes"])}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    request_id   TEXT PRIMARY KEY,
    created_at   DOUBLE PRECISION NOT NULL,
    session_id   TEXT,
    project      TEXT,
    model        TEXT,
    provider     TEXT,
    key_id       TEXT,
    status_code  INTEGER,
    error_code   TEXT,
    outcome      TEXT,
    bytes        INTEGER NOT NULL,
    payload      TEXT NOT NULL
);
"""

_SQLITE_INDEX_TS = "CREATE INDEX IF NOT EXISTS idx_traces_created_at ON traces (created_at);"
_SQLITE_INDEX_SESSION = "CREATE INDEX IF NOT EXISTS idx_traces_session ON traces (session_id);"
_SQLITE_INDEX_REQUEST = (
    "CREATE INDEX IF NOT EXISTS idx_traces_request_id "
    "ON traces (json_extract(payload, '$.request_id'));"
)
_SQLITE_RUNTIME_SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_runtime_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_entries (
    request_id   TEXT PRIMARY KEY,
    created_at   DOUBLE PRECISION NOT NULL,
    session_id   TEXT,
    project      TEXT,
    model        TEXT,
    provider     TEXT,
    key_id       TEXT,
    status_code  INTEGER,
    error_code   TEXT,
    outcome      TEXT,
    bytes        BIGINT NOT NULL,
    payload      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trace_entries_created_at ON trace_entries (created_at);
CREATE INDEX IF NOT EXISTS idx_trace_entries_session ON trace_entries (session_id);
CREATE INDEX IF NOT EXISTS idx_trace_entries_request_id
    ON trace_entries (((payload::jsonb) ->> 'request_id'));
CREATE TABLE IF NOT EXISTS trace_runtime_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class PostgresTraceStore:
    """Shared Postgres trace store using asyncpg (one connection per op)."""

    kind = "postgres"

    def __init__(self, database_url: str, retention: RetentionPolicy | None = None) -> None:
        self._database_url = database_url
        self.retention = retention or RetentionPolicy()
        self._schema_ready = False

    async def _ensure_schema(self, conn: Any) -> None:
        if not self._schema_ready:
            await conn.execute(_PG_SCHEMA)
            self._schema_ready = True

    def insert(self, record: Mapping[str, Any]) -> None:
        run_sync(self._insert(record))

    async def _insert(self, record: Mapping[str, Any]) -> None:
        import asyncpg

        stored = {key: value for key, value in record.items() if not key.startswith("_")}
        payload = _serialise(stored)
        request_id = str(record.get("_store_key") or record.get("request_id") or "")
        if not request_id:
            raise ValueError("trace record missing request_id")
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            await conn.execute(
                """
                INSERT INTO trace_entries
                (request_id, created_at, session_id, project, model, provider,
                 key_id, status_code, error_code, outcome, bytes, payload)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT (request_id) DO NOTHING
                """,
                request_id,
                float(record.get("created_at") or record.get("started_at") or time.time()),
                record.get("session_id"),
                record.get("project"),
                record.get("model"),
                record.get("provider"),
                record.get("key_id"),
                record.get("status_code"),
                record.get("error_code"),
                record.get("outcome"),
                len(payload.encode("utf-8")),
                payload,
            )
        finally:
            await conn.close()

    def get(self, request_id: str) -> dict[str, Any] | None:
        return run_sync(self._get(request_id))

    async def _get(self, request_id: str) -> dict[str, Any] | None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            row = await conn.fetchrow(
                "SELECT payload FROM trace_entries WHERE request_id = $1", request_id
            )
            if row is None:
                row = await conn.fetchrow(
                    """
                    SELECT payload FROM trace_entries
                    WHERE (payload::jsonb) ->> 'request_id' = $1
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    request_id,
                )
        finally:
            await conn.close()
        if row is None:
            return None
        return dict(json.loads(row["payload"]))

    def list_recent(
        self,
        *,
        limit: int = 50,
        session_id: str | None = None,
        project: str | None = None,
        model: str | None = None,
        outcome: str | None = None,
        status_code: int | None = None,
    ) -> list[dict[str, Any]]:
        return run_sync(
            self._list_recent(
                limit=limit,
                session_id=session_id,
                project=project,
                model=model,
                outcome=outcome,
                status_code=status_code,
            )
        )

    async def _list_recent(
        self,
        *,
        limit: int = 50,
        session_id: str | None = None,
        project: str | None = None,
        model: str | None = None,
        outcome: str | None = None,
        status_code: int | None = None,
    ) -> list[dict[str, Any]]:
        import asyncpg

        limit = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("session_id", session_id),
            ("project", project),
            ("model", model),
            ("outcome", outcome),
            ("status_code", status_code),
        ):
            if value is not None:
                params.append(value)
                clauses.append(f"{column} = ${len(params)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = (
            f"SELECT payload FROM trace_entries {where} "
            f"ORDER BY created_at DESC LIMIT ${len(params)}"
        )
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            rows = await conn.fetch(query, *params)
        finally:
            await conn.close()
        return [_summary(json.loads(row["payload"])) for row in rows]

    def list_by_session(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        return self.list_recent(limit=limit, session_id=session_id)

    def get_runtime_flag(self, key: str) -> str | None:
        return run_sync(self._get_runtime_flag(key))

    async def _get_runtime_flag(self, key: str) -> str | None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            row = await conn.fetchrow(
                "SELECT value FROM trace_runtime_settings WHERE key = $1", key
            )
            return str(row["value"]) if row is not None else None
        finally:
            await conn.close()

    def set_runtime_flag(self, key: str, value: str) -> None:
        run_sync(self._set_runtime_flag(key, value))

    async def _set_runtime_flag(self, key: str, value: str) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            await conn.execute(
                """
                INSERT INTO trace_runtime_settings (key, value)
                VALUES ($1, $2)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                key,
                value,
            )
        finally:
            await conn.close()

    def sweep(self, now: float | None = None) -> int:
        return run_sync(self._sweep(now))

    async def _sweep(self, now: float | None = None) -> int:
        import asyncpg

        now = time.time() if now is None else float(now)
        deleted = 0
        policy = self.retention
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            if policy.max_age_days > 0:
                status = await conn.execute(
                    "DELETE FROM trace_entries WHERE created_at < $1",
                    now - policy.max_age_seconds,
                )
                deleted += _rowcount(status)
            if policy.max_count is not None:
                max_count = max(0, int(policy.max_count))
                status = await conn.execute(
                    """
                    DELETE FROM trace_entries WHERE request_id IN (
                        SELECT request_id FROM trace_entries
                        ORDER BY created_at DESC OFFSET $1
                    )
                    """,
                    max_count,
                )
                deleted += _rowcount(status)
            if policy.max_bytes > 0:
                rows = await conn.fetch(
                    "SELECT request_id, bytes FROM trace_entries ORDER BY created_at ASC"
                )
                total = sum(int(row["bytes"]) for row in rows)
                for row in rows:
                    if total <= policy.max_bytes:
                        break
                    await conn.execute(
                        "DELETE FROM trace_entries WHERE request_id = $1", row["request_id"]
                    )
                    total -= int(row["bytes"])
                    deleted += 1
        finally:
            await conn.close()
        return deleted

    def close(self) -> None:  # pragma: no cover - no persistent connection
        return None


def _rowcount(status: str) -> int:
    """Parse asyncpg's ``DELETE n`` command tag."""
    try:
        return int(str(status).split()[-1])
    except (ValueError, IndexError):
        return 0


def _retention_from_settings(settings: Settings) -> RetentionPolicy:
    return RetentionPolicy(
        max_age_days=settings.trace_retention_days,
        max_bytes=settings.trace_retention_bytes,
        max_count=settings.trace_retention_max_count,
    )


def _backend_kind(settings: Settings) -> str:
    choice = (settings.trace_store or "auto").strip().lower()
    if choice in {"postgres", "postgresql"}:
        return "postgres"
    if choice in {"sqlite", "embedded", "local"}:
        return "sqlite"
    return "postgres" if settings.database_url_str else "sqlite"


def _store_cache_key(settings: Settings) -> tuple[Any, ...]:
    kind = _backend_kind(settings)
    retention = (
        settings.trace_retention_days,
        settings.trace_retention_bytes,
        settings.trace_retention_max_count,
    )
    if kind == "postgres":
        return (kind, settings.database_url_str, retention)
    return (kind, os.path.abspath(settings.trace_db_path), retention)


def get_trace_store(settings: Settings | None = None) -> TraceStore:
    """Return the configured trace store, creating it lazily."""
    global _store, _store_key
    settings = settings or get_settings()
    key = _store_cache_key(settings)
    with _store_lock:
        if _store is not None and _store_key == key:
            return _store
        if _store is not None:
            with contextlib.suppress(Exception):
                _store.close()
        retention = _retention_from_settings(settings)
        if key[0] == "postgres":
            url = settings.database_url_str
            if not url:
                raise RuntimeError("TRACE_STORE=postgres requires DATABASE_URL")
            store: TraceStore = PostgresTraceStore(url, retention)
        else:
            store = SQLiteTraceStore(settings.trace_db_path, retention)
        _store = store
        _store_key = key
        return store


def reset_trace_store_cache() -> None:
    """Drop the cached store. Used by tests after changing settings."""
    global _store, _store_key
    with _store_lock:
        if _store is not None:
            with contextlib.suppress(Exception):
                _store.close()
        _store = None
        _store_key = None


def _maybe_sweep(store: TraceStore, settings: Settings) -> None:
    global _last_sweep_monotonic
    interval = max(0.0, float(settings.trace_sweep_interval_seconds))
    now = time.monotonic()
    with _state_lock:
        due = interval <= 0.0 or _last_sweep_monotonic == 0.0
        if due:
            _last_sweep_monotonic = now
        elif now - _last_sweep_monotonic >= interval:
            due = True
            _last_sweep_monotonic = now
    if not due:
        return
    sweep_fn = getattr(store, "sweep", None)
    if sweep_fn is None:
        return
    try:
        sweep_fn()
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_retention_sweep_failed error_type=%s", type(exc).__name__)


def record_trace(
    record: Mapping[str, Any],
    *,
    store: TraceStore | None = None,
    export: bool = True,
    sweep: bool = True,
) -> bool:
    """Best-effort insert, OTLP export and retention sweep. Never raises."""
    try:
        settings = get_settings()
        target = store or get_trace_store(settings)
        target.insert(record)
        if export:
            try:
                from opengateway.otel import export_trace

                export_trace(record, settings=settings)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("otel_export_hook_failed error_type=%s", type(exc).__name__)
        if sweep:
            _maybe_sweep(target, settings)
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_store_write_failed error_type=%s", type(exc).__name__)
        return False
    _mark_ok()
    return True


# ── Read paths and status ───────────────────────────────────────────────────


def sweep_retention(
    *,
    now: float | None = None,
    store: TraceStore | None = None,
    settings: Settings | None = None,
) -> int:
    """Run a trace retention sweep independent of request writes."""
    settings = settings or get_settings()
    try:
        target = store or get_trace_store(settings)
        sweep_fn = getattr(target, "sweep", None)
        if sweep_fn is None:
            return 0
        deleted = int(sweep_fn(now))
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_retention_sweep_failed error_type=%s", type(exc).__name__)
        return 0
    _mark_ok()
    return deleted


def _retention_cutoff(settings: Settings) -> float | None:
    max_age_days = float(settings.trace_retention_days)
    if max_age_days <= 0:
        return None
    return time.time() - max_age_days * 86400.0


def _record_within_retention(record: Mapping[str, Any], cutoff: float | None) -> bool:
    if cutoff is None:
        return True
    created = record.get("created_at")
    if created is None:
        created = record.get("started_at")
    if not isinstance(created, (int, float, str)):
        return True
    try:
        return float(created) >= cutoff
    except (TypeError, ValueError):
        return True


def get_trace(request_id: str) -> dict[str, Any] | None:
    settings = get_settings()
    try:
        store = get_trace_store(settings)
        record = store.get(request_id)
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_store_read_failed error_type=%s", type(exc).__name__)
        raise
    if record is not None and not _record_within_retention(record, _retention_cutoff(settings)):
        return None
    _mark_ok()
    return record


def list_traces(
    *,
    limit: int = 50,
    session_id: str | None = None,
    project: str | None = None,
    model: str | None = None,
    outcome: str | None = None,
    status_code: int | None = None,
) -> list[dict[str, Any]]:
    settings = get_settings()
    try:
        store = get_trace_store(settings)
        traces = store.list_recent(
            limit=limit,
            session_id=session_id,
            project=project,
            model=model,
            outcome=outcome,
            status_code=status_code,
        )
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_store_list_failed error_type=%s", type(exc).__name__)
        raise
    cutoff = _retention_cutoff(settings)
    traces = [item for item in traces if _record_within_retention(item, cutoff)]
    _mark_ok()
    return traces


def session_traces(session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    settings = get_settings()
    try:
        store = get_trace_store(settings)
        traces = store.list_by_session(session_id, limit=limit)
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("trace_store_session_failed error_type=%s", type(exc).__name__)
        raise
    cutoff = _retention_cutoff(settings)
    traces = [item for item in traces if _record_within_retention(item, cutoff)]
    _mark_ok()
    return traces


def observability_status() -> dict[str, Any]:
    """Current observability state: ``ok``, ``degraded`` or ``disabled``."""
    settings = get_settings()
    recording = recording_enabled(settings)
    pinned = recording_pinned(settings)
    backend = _backend_kind(settings)
    state: str
    if not recording:
        state = "disabled"
    else:
        try:
            get_trace_store(settings)
        except Exception as exc:
            _mark_degraded(exc)
        state = "degraded" if _is_degraded() else "ok"
    try:
        from opengateway.audit import audit_status
        from opengateway.budgets import ledger_status
        from opengateway.otel import otel_status

        export_status = otel_status(settings)
        audit_state = audit_status(settings)
        budget_ledger = ledger_status()
    except Exception:  # pragma: no cover - defensive
        export_status = {"enabled": False, "destinations": []}
        audit_state = {"enabled": False, "state": "degraded"}
        budget_ledger = {"status": "degraded", "pending_spooled": 0, "last_error": None}
    return {
        "state": state,
        "recording": recording,
        "pinned": pinned,
        "runtime_toggle_allowed": not pinned,
        "text_capture_enabled": bool(settings.trace_capture_text),
        "backend": backend,
        "retention": {
            "max_age_days": settings.trace_retention_days,
            "max_bytes": settings.trace_retention_bytes,
            "max_count": settings.trace_retention_max_count,
        },
        "export": export_status,
        "ingest": {
            "enabled": bool(settings.trace_ingest_token) and recording,
            "token_configured": bool(settings.trace_ingest_token),
        },
        "audit": audit_state,
        "budget_ledger": budget_ledger,
        "last_error": _last_error_value(),
        "per_replica": backend == "sqlite",
        "runtime_toggle_scope": "shared_store",
    }
