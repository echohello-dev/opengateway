"""In-process token counter for the Mojo Prometheus scrape.

The FastAPI server records ``opengateway_tokens_total`` through
``opengateway.metrics``. The Mojo server does not use that registry.
Completions that go through this bridge increment the counter below,
and ``GET /metrics`` appends :func:`render_token_metrics` to flare's
exposition.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_totals: dict[str, int] = {}

_HEADER = (
    "# HELP opengateway_tokens_total "
    "Tokens reported by successful Mojo chat completions.\n"
    "# TYPE opengateway_tokens_total counter\n"
)


def reset_token_metrics() -> None:
    """Drop observed totals. Tests use this so series do not leak."""
    with _lock:
        _totals.clear()


def observe_bridge_tokens(model: str, total_tokens: int) -> None:
    """Count ``usage.total_tokens`` from a finished Mojo chat completion.

    A missing or zero total adds nothing. Callers skip this when the
    client cancels before the stream finishes, and they do not call it
    when the request fails before a completion is returned.
    """
    if total_tokens <= 0 or not model:
        return
    from opengateway.config import get_settings

    if not get_settings().enable_metrics:
        return
    with _lock:
        _totals[model] = _totals.get(model, 0) + total_tokens


def render_token_metrics() -> str:
    """Return Prometheus text for ``opengateway_tokens_total``."""
    with _lock:
        items = sorted(_totals.items())
    parts = [_HEADER]
    for model, total in items:
        escaped = _escape_label(model)
        parts.append(f'opengateway_tokens_total{{model="{escaped}"}} {total}\n')
    return "".join(parts)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
