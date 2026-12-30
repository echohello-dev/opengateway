"""Prometheus HTTP metrics for the FastAPI dev server.

The Mojo server already serves ``GET /metrics`` with flare's
``flare_http_*`` series. This module is the FastAPI counterpart. It
uses a private registry so the scrape does not include the default
process collector, and a raw ASGI wrapper so streaming responses are
not buffered.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from opengateway.config import get_settings

# Default client buckets stop at 10s. Chat completions often run longer,
# so the histogram keeps those requests out of +Inf.
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)

REGISTRY = CollectorRegistry()

REQUESTS = Counter(
    "opengateway_http_requests",
    "HTTP requests served by the FastAPI dev server.",
    ("method", "path", "status"),
    registry=REGISTRY,
)
DURATION = Histogram(
    "opengateway_http_request_duration_seconds",
    "HTTP request latency for the FastAPI dev server.",
    ("method", "path"),
    buckets=_BUCKETS,
    registry=REGISTRY,
)
IN_FLIGHT = Gauge(
    "opengateway_http_requests_in_flight",
    "HTTP requests currently being served by the FastAPI dev server.",
    registry=REGISTRY,
)
ERRORS = Counter(
    "opengateway_http_errors",
    "HTTP responses with status 500 or higher from the FastAPI dev server.",
    ("method", "path"),
    registry=REGISTRY,
)
TOKENS = Counter(
    "opengateway_tokens",
    "Tokens reported by successful FastAPI chat completions.",
    ("model",),
    registry=REGISTRY,
)


def reset_metrics() -> None:
    """Drop observed samples. Tests use this so series do not leak."""
    REQUESTS.clear()
    DURATION.clear()
    ERRORS.clear()
    TOKENS.clear()
    IN_FLIGHT.set(0)


def in_flight() -> float:
    """Current in-flight gauge value."""
    family = next(iter(IN_FLIGHT.collect()))
    if not family.samples:
        return 0.0
    return float(family.samples[0].value)


def observe_http_request(method: str, path: str, status: int, duration_seconds: float) -> None:
    """Record one completed HTTP request."""
    REQUESTS.labels(method, path, str(status)).inc()
    DURATION.labels(method, path).observe(duration_seconds)
    if status >= 500:
        ERRORS.labels(method, path).inc()


def _configured_model_labels() -> set[str]:
    settings = get_settings()
    labels: set[str] = set()
    for rule in settings.routes:
        if rule.model:
            labels.add(rule.model)
    for raw in settings.models:
        if isinstance(raw, dict):
            model_id = raw.get("id")
            if isinstance(model_id, str) and model_id:
                labels.add(model_id)
            aliases = raw.get("aliases")
            if isinstance(aliases, list):
                labels.update(str(alias) for alias in aliases if isinstance(alias, str) and alias)
    return labels


def model_metric_label(model: str) -> str:
    """Bound the ``model`` label cardinality to configured models."""
    if not isinstance(model, str) or not model:
        return "unknown"
    known = _configured_model_labels()
    if model in known:
        return model
    return "other"


def observe_tokens(model: str, total_tokens: int) -> None:
    """Count ``usage.total_tokens`` from a finished chat completion.

    A missing or zero total adds nothing. When metrics are disabled the
    counter stays at zero, matching the HTTP middleware. Unknown model
    names collapse to ``other`` so clients cannot grow the registry.
    """
    if total_tokens <= 0 or not get_settings().enable_metrics:
        return
    TOKENS.labels(model_metric_label(model)).inc(total_tokens)


def render_metrics() -> tuple[bytes, str]:
    """Return the Prometheus text exposition and its content type."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def _route_label(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


@dataclass
class _Outcome:
    status: int = 500
    sent: bool = False
    failed: bool = False


class HttpMetricsMiddleware:
    """Count, time, and track in-flight HTTP requests.

    ``GET /metrics`` is excluded so a scrape does not count itself.
    When ``enable_metrics`` is false the middleware is a no-op.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return
        if not get_settings().enable_metrics:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", ""))
        outcome = _Outcome()
        started = time.perf_counter()
        IN_FLIGHT.inc()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                outcome.status = int(message["status"])
                outcome.sent = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            outcome.failed = True
            raise
        finally:
            IN_FLIGHT.dec()
            if outcome.sent or outcome.failed:
                status = outcome.status if outcome.sent else 500
                observe_http_request(
                    method,
                    _route_label(scope),
                    status,
                    time.perf_counter() - started,
                )
