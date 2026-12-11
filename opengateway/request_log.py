"""One JSON line per chat completion, shared by both servers.

The README asks for a log with key, model, latency, tokens, and cost.
The line is INFO on ``opengateway.request``, so ``LOG_LEVEL`` filters it.
The bearer token and the message body are never included.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from opengateway.config import RouteRule

logger = logging.getLogger("opengateway.request")


def tokens_from_usage(usage: Mapping[str, Any] | None) -> tuple[int, int, int]:
    """Return prompt, completion, and total token counts.

    A missing usage object is all zeros. A total of zero is filled from
    the prompt and completion counts when those are present.
    """
    if not usage:
        return 0, 0, 0
    prompt = _count(usage.get("prompt_tokens"))
    completion = _count(usage.get("completion_tokens"))
    total = _count(usage.get("total_tokens"))
    if total == 0:
        total = prompt + completion
    return prompt, completion, total


def usage_cost_usd(route: RouteRule | None, usage: Mapping[str, Any] | None) -> float | None:
    """Price ``usage`` with the route, or return None when the price is unknown.

    Unpriced rules (both per-1k prices left at zero) and attempts with no
    usage object stay null. A priced rule with a zero-token usage is 0.
    """
    if route is None or not usage:
        return None
    if route.input_price_per_1k == 0 and route.output_price_per_1k == 0:
        return None
    prompt, completion, _total = tokens_from_usage(usage)
    cost = (prompt / 1000.0) * route.input_price_per_1k
    cost += (completion / 1000.0) * route.output_price_per_1k
    return round(cost, 8)


def log_chat_completion(
    *,
    key_id: str,
    model: str,
    status: int,
    latency_ms: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cost_usd: float | None = None,
    stream: bool = False,
) -> None:
    """Write one chat-completion JSON object. No bearer token, no messages."""
    payload = {
        "event": "chat_completion",
        "key_id": key_id,
        "model": model,
        "status": status,
        "latency_ms": round(latency_ms, 3),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "stream": stream,
    }
    logger.info("%s", json.dumps(payload, separators=(",", ":")))


def log_chat_outcome(
    *,
    key_id: str,
    model: str,
    status: int,
    started: float,
    stream: bool = False,
    usage: Mapping[str, Any] | None = None,
    route: RouteRule | None = None,
) -> None:
    """Log one attempt from a ``perf_counter`` start and an optional usage object."""
    prompt_tokens, completion_tokens, total_tokens = tokens_from_usage(usage)
    log_chat_completion(
        key_id=key_id,
        model=model,
        status=status,
        latency_ms=(time.perf_counter() - started) * 1000.0,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=usage_cost_usd(route, usage),
        stream=stream,
    )


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0:
        return 0
    return int(value)
