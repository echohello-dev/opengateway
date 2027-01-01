"""Streaming chat completion entry point callable from Mojo.

The Mojo ``/v1/chat/completions`` handler calls ``start_streaming_chat``
for requests with ``stream: true``. Validation (auth, model access,
budget, cost cap) runs synchronously on the calling thread so a bad
request fails before any SSE headers are written; only the upstream
HTTP call moves to a background thread.

The background thread drives the async provider's ``chat_stream``
generator and pushes OpenAI-shaped SSE frames (``data: {...}\\n\\n``)
into a bounded queue. The Mojo side pulls frames through
``next_chunk`` from a ``ChunkSource`` struct, one frame per writable
edge; the queue's ``maxsize`` couples upstream reads to downstream
drain, so a slow client pauses the provider stream instead of growing
memory without bound.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Sequence
from typing import Any

from opengateway.budgets import (
    ConcurrencyLease,
    LimitContext,
    acquire_concurrency,
    evaluate_request,
    now_iso,
    record_spend,
    release_reservation,
)
from opengateway.capabilities import capabilities_for
from opengateway.catalogue import (
    ProviderTarget,
    enforce_workspace_active,
    parse_provider_controls,
    resolve_model,
    trust_headers_for_model,
)
from opengateway.config import get_settings
from opengateway.errors import (
    UPSTREAM_MESSAGE,
    ModelNotFoundError,
    PermissionDeniedError,
    ProviderNotConfiguredError,
    UpstreamError,
    stream_error_frame,
    upstream_envelope,
    upstream_error_code,
)
from opengateway.failover import (
    effective_targets,
    parse_max_attempts_header,
    validate_max_attempts,
)
from opengateway.fidelity import (
    check_structured_output,
    extract_stream_delta_content,
    negotiate_request,
    parse_fidelity_policy,
    structured_output_error,
    structured_output_requirement,
)
from opengateway.guardrails import apply_stream_output_guardrails, run_input_guardrails
from opengateway.mojo_bridge.auth import authenticate_authorization
from opengateway.mojo_bridge.chat import (
    _enforce_budget,
    _enforce_model_access,
    _enforce_rate_limit,
    _enforce_tpm_limit,
    _load_provider_class,
    _validate_request,
)
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    chat_stream_with_fallback,
    first_frame_deadline_s,
    resolve_route,
)
from opengateway.mojo_bridge.token_metrics import observe_bridge_tokens
from opengateway.request_log import log_chat_outcome
from opengateway.sse import format_data_event
from opengateway.traces import TraceContext, provider_name

logger = logging.getLogger("opengateway.mojo_bridge.stream")

# Chunk protocol between the Python pump thread and the Mojo
# ``ChunkSource``: next_chunk returns (code, payload) where code is
# _DATA with a frame string, or _EOF with an empty payload.
_DATA = 0
_EOF = 2

_QUEUE_MAXSIZE = 64
_DONE_FRAME = "data: [DONE]\n\n"
# The generator cancels itself at its first-frame deadline. The waiting thread
# allows it this much longer, as a backstop against a stuck pump.
_PUMP_GRACE_S = 5.0


def _extract_total_tokens(chunk: str) -> int:
    """Pull ``usage.total_tokens`` out of a raw SSE chunk payload.

    Returns 0 when the chunk carries no usage object. Kept for callers
    that only need the scalar total.
    """
    usage = _extract_usage(chunk)
    return int(usage.get("total_tokens", 0)) if usage else 0


def _extract_usage(chunk: str) -> dict[str, int] | None:
    """Pull token counts out of a raw SSE chunk payload.

    Returns None when the chunk carries no usage object (every chunk
    except the final one, when ``stream_options.include_usage`` is
    set). Parse failures are treated as no-usage. The frame must
    flow to the client regardless.
    """
    if '"usage"' not in chunk:
        return None
    import json

    try:
        payload = json.loads(chunk)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("usage")
    if not isinstance(raw, dict) or not raw:
        return None
    prompt = _usage_count(raw.get("prompt_tokens"))
    completion = _usage_count(raw.get("completion_tokens"))
    total = _usage_count(raw.get("total_tokens"))
    if total == 0:
        total = prompt + completion
    if total == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _usage_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0:
        return 0
    return int(value)


class StreamHandle:
    """One in-flight streaming chat completion.

    The Mojo layer holds this as an opaque ``PythonObject`` and calls
    ``next_chunk`` / ``cancel`` on it. All coordination is through the
    bounded queue plus the cancel event; no shared mutable state.

    The provider path is resolved at construction time via the routing
    table so the pump thread doesn't re-resolve on every chunk.
    """

    def __init__(
        self,
        body: dict[str, Any],
        primary_module: str,
        fallback_module: str | None,
        key_id: str = "",
        trace: TraceContext | None = None,
        route: Any = None,
        providers: Sequence[ProviderTarget] | None = None,
        max_attempts: int | None = None,
        budget_ctx: LimitContext | None = None,
        accepted_at: str | None = None,
        resolved: Any = None,
        lease: ConcurrencyLease | None = None,
        workspace_id: str | None = None,
        reservation_id: str | None = None,
        started: float | None = None,
    ) -> None:
        self._body = body
        self._primary_module = primary_module
        self._fallback_module = fallback_module
        self._providers = tuple(providers) if providers else None
        self._key_id = key_id
        self._trace = trace
        self._route = route
        self._max_attempts = max_attempts
        self._budget_ctx = budget_ctx
        self._accepted_at = accepted_at
        self._resolved = resolved
        self._lease = lease
        self._workspace_id = workspace_id
        self._reservation_id = reservation_id
        model = body.get("model")
        self._model = model if isinstance(model, str) else ""
        self._started = time.perf_counter() if started is None else started
        self._usage: dict[str, int] | None = None
        self._logged = False
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._cancel = threading.Event()
        # Set once the stream is known to have started or failed.
        self._ready = threading.Event()
        self._failure: BaseException | None = None

    def wait_until_started(self, timeout_s: float) -> None:
        """Block until the first upstream frame, or raise why there is none."""
        if not self._ready.wait(timeout_s):
            self.cancel()
            raise UpstreamError("no upstream frame before the deadline", "upstream_timeout")
        if self._failure is not None:
            raise self._failure

    # ── Mojo-facing surface ──────────────────────────────────────────

    def next_chunk(self, timeout_s: float) -> tuple[int, str]:
        """Block up to ``timeout_s`` for the next SSE frame.

        Returns:
            ``(_DATA, frame)`` when a frame is ready, or ``(_EOF, "")``
            once the stream is complete. A timeout returns
            ``(_DATA, "")``; the Mojo caller loops and re-checks its
            cancel token, so a stalled upstream cannot wedge the
            reactor.
        """
        try:
            item = self._queue.get(timeout=timeout_s)
        except queue.Empty:
            return (_DATA, "")
        if item is None:
            return (_EOF, "")
        return (_DATA, item)

    def cancel(self) -> None:
        """Signal the pump thread to stop producing frames.

        Called by the Mojo ``ChunkSource`` when the client disconnects
        or the request deadline fires. Best-effort: the pump checks the
        event between frames and inside its queue-put retry loop.
        """
        self._cancel.set()

    # ── Pump thread ──────────────────────────────────────────────────

    def start(self) -> None:
        thread = threading.Thread(
            target=self._pump,
            name="opengateway-sse-pump",
            daemon=True,
        )
        thread.start()

    def _pump(self) -> None:
        try:
            import asyncio

            asyncio.run(self._run())
        except Exception as exc:
            logger.exception("streaming pump crashed before event loop start")
            if not self._ready.is_set():
                self._failure = UpstreamError(UPSTREAM_MESSAGE, upstream_error_code(exc))
            if self._failure is None:
                self._emit_log()
        finally:
            self._ready.set()
            self._offer(None)

    def _emit_log(self, usage: dict[str, int] | None = None) -> None:
        """One JSON line for this stream. Safe to call twice."""
        if self._logged:
            return
        self._logged = True
        log_chat_outcome(
            key_id=self._key_id,
            model=self._model,
            status=200,
            started=self._started,
            stream=True,
            usage=usage if usage is not None else self._usage,
            route=self._route,
        )

    async def _run(self) -> None:
        from opengateway.usage import (
            extract_completion_delta,
            has_observed_usage,
            settle_stream_usage,
        )

        total_tokens = 0
        usage: dict[str, int] = {}
        stream_failed = False
        content_parts: list[str] = []
        completion_parts: list[str] = []
        settled_usage: dict[str, int] = {"total_tokens": 0}
        requirement = structured_output_requirement(self._body)
        attempts = self._trace.attempts if self._trace is not None else None
        try:
            guardrail_blocked = False
            async for chunk in chat_stream_with_fallback(
                self._body,
                primary_module=self._primary_module,
                fallback_module=self._fallback_module,
                cancel=self._cancel,
                providers=self._providers,
                workspace_id=self._workspace_id,
                attempts=attempts,
                max_attempts=self._max_attempts,
            ):
                model_name = self._body.get("model")
                chunk, blocked = apply_stream_output_guardrails(
                    chunk,
                    model=str(model_name) if model_name is not None else None,
                    workspace=self._workspace_id,
                    trace=self._trace,
                    key_id=self._key_id,
                    request_id=(self._trace.request_id if self._trace is not None else None),
                )
                if blocked is not None:
                    guardrail_blocked = True
                    stream_failed = True
                    if self._trace is not None:
                        self._trace.finish_error(
                            blocked,
                            status_code=200,
                            route=self._route,
                            provider=self._provider_from_attempts(),
                            primary_provider=provider_name(self._primary_module),
                        )
                    if not self._cancel.is_set():
                        self._offer(stream_error_frame(blocked))
                    break
                parsed_usage = _extract_usage(chunk)
                if parsed_usage:
                    usage = parsed_usage
                    self._usage = parsed_usage
                    total_tokens = int(parsed_usage.get("total_tokens", 0))
                completion_piece = extract_completion_delta(chunk)
                if completion_piece:
                    completion_parts.append(completion_piece)
                if self._trace is not None:
                    self._trace.capture_stream_chunk(chunk)
                piece = extract_stream_delta_content(chunk)
                if piece:
                    content_parts.append(piece)
                self._offer(format_data_event(chunk))
                self._ready.set()
            failure: str | None = None
            if not guardrail_blocked:
                failure = check_structured_output(requirement, "".join(content_parts))
            if failure is not None:
                stream_failed = True
                if self._trace is not None:
                    self._trace.finish_error(
                        status_code=200,
                        error_code="structured_output_failed",
                        error_message=failure,
                        route=self._route,
                        provider=self._provider_from_attempts(),
                        primary_provider=provider_name(self._primary_module),
                    )
                self._offer(stream_error_frame(structured_output_error(failure)))
            elif not guardrail_blocked:
                self._offer(_DONE_FRAME)
        except StreamFallbackError as exc:
            stream_failed = True
            logger.warning(
                "upstream streaming failure",
                extra={
                    "primary": self._primary_module,
                    "fallback": self._fallback_module,
                    "on_fallback": exc.on_fallback,
                },
                exc_info=exc.original,
            )
            if self._trace is not None:
                self._trace.finish_error(
                    status_code=200,
                    error_code="upstream_error",
                    error_message="upstream provider error",
                    route=self._route,
                    provider=self._provider_from_attempts(),
                    primary_provider=provider_name(self._primary_module),
                )
            # We've already committed to a 200 stream, so the failure
            # goes out as the dialect-native in-stream error event
            # (``data: {"error": ...}`` then ``[DONE]``), after any text
            # already sent (ADR-005 §6).
            code = upstream_error_code(exc.original)
            if not self._ready.is_set():
                self._failure = UpstreamError(UPSTREAM_MESSAGE, code)
            elif not self._cancel.is_set():
                self._offer_upstream_error(code)
        except Exception as exc:
            stream_failed = True
            logger.exception("upstream streaming failure")
            if self._trace is not None:
                self._trace.finish_error(
                    status_code=200,
                    error_code="upstream_error",
                    error_message="upstream provider error",
                    route=self._route,
                    provider=self._provider_from_attempts(),
                    primary_provider=provider_name(self._primary_module),
                )
            code = upstream_error_code(exc)
            if not self._ready.is_set():
                self._failure = UpstreamError(UPSTREAM_MESSAGE, code)
            elif not self._cancel.is_set():
                self._offer_upstream_error(code)
        finally:
            observed = dict(usage)
            if total_tokens and not observed:
                observed["total_tokens"] = total_tokens
            completion_text = "".join(completion_parts)
            cancelled = self._cancel.is_set()
            failed_only = stream_failed and not cancelled
            skip_empty_failure = (
                failed_only and not completion_text and not has_observed_usage(observed)
            )
            if not skip_empty_failure:
                settled_usage, metadata = settle_stream_usage(
                    self._body,
                    completion_text,
                    observed,
                    cancelled=cancelled,
                    failed=failed_only,
                )
                total_tokens = int(settled_usage.get("total_tokens") or 0)
                record_usage_for(self._key_id, total_tokens)
                model = self._body.get("model")
                if isinstance(model, str):
                    observe_bridge_tokens(model, total_tokens)
                    if self._budget_ctx is not None and total_tokens > 0:
                        record_spend(
                            self._budget_ctx,
                            model,
                            settled_usage,
                            route=self._route,
                            resolved=self._resolved,
                            accepted_at=self._accepted_at,
                            metadata=metadata,
                            reservation_id=self._reservation_id,
                        )
                        self._reservation_id = None
            if self._reservation_id:
                release_reservation(self._reservation_id)
                self._reservation_id = None
            if self._lease is not None:
                self._lease.release()
                self._lease = None
            if self._trace is not None:
                if cancelled:
                    self._trace.finish_cancelled(usage=settled_usage)
                elif not stream_failed:
                    self._trace.finish_success(
                        route=self._route,
                        provider=self._provider_from_attempts(),
                        primary_provider=provider_name(self._primary_module),
                        usage=settled_usage,
                        stream=True,
                    )
                self._trace.submit()
            if self._failure is None:
                self._emit_log(settled_usage or self._usage)
            self._ready.set()

    def _offer_upstream_error(self, code: str) -> None:
        import json

        self._offer(format_data_event(json.dumps(upstream_envelope(code))))
        self._offer(_DONE_FRAME)

    def _provider_from_attempts(self) -> str | None:
        if self._trace is None:
            return None
        for attempt in reversed(self._trace.attempts):
            if attempt.get("outcome") == "success":
                value = attempt.get("provider")
                return str(value) if value else None
        if self._trace.attempts:
            value = self._trace.attempts[-1].get("provider")
            return str(value) if value else None
        return None

    def _offer(self, item: str | None, deadline_s: float = 2.0) -> None:
        """Put ``item`` on the queue with backpressure, respecting cancel.

        Blocks while the queue is full (that *is* the backpressure: a
        slow client stops the pump, which stops the upstream read).
        Gives up after ``deadline_s`` so a cancelled stream can never
        leak the thread.
        """
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if self._cancel.is_set() and item is not None:
                return
            try:
                self._queue.put(item, timeout=0.05)
                return
            except queue.Full:
                continue


def start_streaming_chat(
    body: dict[str, Any],
    authorization: str | None,
    provider_module: str,
    fidelity_header: str | None = None,
    provider_header: str | None = None,
    provider_order_header: str | None = None,
    *,
    _trace: TraceContext | None = None,
    max_attempts_header: str | None = None,
    started: float | None = None,
) -> dict[str, Any]:
    """Validate a streaming request and start the pump thread.

    Raises the same exceptions as :func:`chat_completion` (mapped to
    error envelopes by :func:`handle_chat_stream` in the package
    ``__init__``), so the Mojo handler can return a non-SSE error
    response before any streaming headers are emitted.
    """
    if started is None:
        started = time.perf_counter()
    trace = _trace
    route: Any = None
    primary_module = ""
    lease: ConcurrencyLease | None = None
    reservation_id: str | None = None
    try:
        auth = authenticate_authorization(authorization)
        if trace is None:
            from opengateway.traces import new_trace

            trace = new_trace(
                request_id=f"req-{time.perf_counter_ns()}",
                headers={},
                key_id=auth.key_id,
                authorization=authorization,
                workspace=auth.workspace_id,
            )
        trace.take_request(body)
        _validate_request(body)
        body = run_input_guardrails(
            body,
            model=str(body.get("model")),
            workspace=auth.workspace_id,
            trace=trace,
            key_id=auth.key_id,
            request_id=(trace.request_id if trace is not None else None),
        )
        policy = parse_fidelity_policy(fidelity_header)
        allow, preference = parse_provider_controls(provider_header, provider_order_header)
        max_attempts = parse_max_attempts_header(max_attempts_header)
        enforce_workspace_active(workspace_id=auth.workspace_id)
        resolved = None
        resolution_error: ModelNotFoundError | None = None
        try:
            resolved = resolve_model(
                body["model"],
                provider_allow=allow,
                provider_order=preference,
                default_module=provider_module,
                request_body=body,
                key_models=auth.models,
                workspace_id=auth.workspace_id,
            )
        except ModelNotFoundError as exc:
            resolution_error = exc
        if resolved is not None:
            _enforce_model_access(auth, body["model"], resolved)
        elif auth.models is not None and body["model"] not in auth.models:
            raise PermissionDeniedError(f"model not allowed for this key: {body['model']}")
        _enforce_budget(auth)
        if resolution_error is not None:
            raise resolution_error
        assert resolved is not None

        route, _resolved_primary = resolve_route(body["model"], default_module=provider_module)
        model_name = str(body["model"])
        budget_ctx = LimitContext.from_auth(auth, model_name)
        accepted_at = now_iso()
        evaluation = evaluate_request(
            budget_ctx,
            model_name,
            body,
            route=route,
            resolved=resolved,
        )
        reservation_id = evaluation.reservation_id
        lease = acquire_concurrency(budget_ctx, evaluation.applicable_budgets)
        _enforce_rate_limit(auth.key_id, auth.rpm_limit)
        _enforce_tpm_limit(
            auth.key_id,
            auth.tpm_limit,
            body,
            route=route,
        )

        targets = resolved.targets
        attempt_cap = validate_max_attempts(
            max_attempts if max_attempts is not None else get_settings().max_native_attempts
        )
        targets = effective_targets(targets, attempt_cap)
        primary_module = targets[0].module
        fallback_module = targets[1].module if len(targets) > 1 else None

        # Fidelity negotiation runs synchronously before the pump thread (and
        # before any SSE headers are written), so strict refusals are plain
        # JSON errors on the Mojo server too.
        capabilities = capabilities_for(resolved.selected_model or model_name, primary_module)
        negotiation = negotiate_request(body, capabilities, policy)
        effective_body = negotiation.body

        # Pre-flight provider credentials before committing to a 200 stream.
        from opengateway.mojo_bridge.routing import (
            _provider_requires_credential,
            preflight_provider_credential,
        )

        if _provider_requires_credential(primary_module) and not preflight_provider_credential(
            primary_module, workspace_id=auth.workspace_id
        ):
            raise ProviderNotConfiguredError(primary_module)

        # Import the primary adapter before the pump starts. A missing module
        # raises ProviderAdapterMissingError here, so handle_chat_stream can
        # return 503 before the Mojo handler commits to an SSE response.
        _load_provider_class(primary_module)

        handle = StreamHandle(
            effective_body,
            primary_module=primary_module,
            fallback_module=fallback_module,
            key_id=auth.key_id,
            trace=trace,
            route=route,
            providers=targets,
            max_attempts=max_attempts,
            budget_ctx=budget_ctx,
            accepted_at=accepted_at,
            resolved=resolved,
            lease=lease,
            workspace_id=auth.workspace_id,
            reservation_id=reservation_id,
            started=started,
        )
        handle.start()
        lease = None
        reservation_id = None
        handle.wait_until_started(first_frame_deadline_s() + _PUMP_GRACE_S)
        response_headers = dict(evaluation.headers)
        response_headers.update(negotiation.headers())
        response_headers.update(trust_headers_for_model(model_name))
        headers = [[name, value] for name, value in response_headers.items()]
        return {"status": 200, "handle": handle, "headers": headers}
    except Exception as exc:
        if reservation_id:
            release_reservation(reservation_id)
            reservation_id = None
        if lease is not None:
            lease.release()
            lease = None
        if trace is not None:
            trace.finish_error(
                exc,
                route=route,
                provider=None,
                primary_provider=provider_name(primary_module),
            )
            trace.submit()
        raise


def _routing_module_name(provider: str) -> str:
    if "." in provider:
        return provider
    return f"opengateway.providers.{provider}"
