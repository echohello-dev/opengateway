"""Shared token-usage estimation for streaming settlement.

Streaming providers normally emit a terminal usage frame, but a client can
disconnect or an upstream can omit it. Accounting must still settle what was
consumed: use the last observed usage when available, otherwise estimate the
prompt from the request and the completion from the streamed deltas. Records
carry metadata marking estimates and cancelled/partial streams so reports can
distinguish them from provider-reported usage.
"""

from __future__ import annotations

import json
from typing import Any


def estimate_completion_tokens(text: str) -> int:
    """Conservative ``chars / 4`` completion estimate (0 for no output)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def estimate_prompt_tokens(body: dict[str, Any]) -> int:
    from opengateway.dialects.common import estimate_input_tokens

    try:
        return estimate_input_tokens(body)
    except Exception:
        return 1


def requested_max_output_tokens(body: dict[str, Any], default: int | None = None) -> int:
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = body.get(key)
        if value is None:
            continue
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            continue
    return max(0, int(default)) if default is not None else 4096


def estimate_request_tokens(body: dict[str, Any], max_output_tokens: int | None = None) -> int:
    """Conservative admission token estimate for TPM enforcement."""
    return estimate_prompt_tokens(body) + requested_max_output_tokens(body, max_output_tokens)


def _collect_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces: list[str] = []
        for item in value:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    pieces.append(text)
        return "".join(pieces)
    return ""


def extract_completion_delta(chunk: str) -> str:
    """Extract streamed output text for conservative token estimation.

    Includes assistant content, reasoning content when present and tool-call
    names/arguments so tool-only streams are not settled as zero output.
    """
    try:
        payload = json.loads(chunk)
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    pieces: list[str] = []
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message")
            if not isinstance(delta, dict):
                continue
            pieces.append(_collect_text(delta.get("content")))
            for key in ("reasoning_content", "reasoning"):
                pieces.append(_collect_text(delta.get(key)))
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function")
                    if isinstance(function, dict):
                        name = function.get("name")
                        arguments = function.get("arguments")
                        if isinstance(name, str):
                            pieces.append(name)
                        if isinstance(arguments, str):
                            pieces.append(arguments)
    return "".join(pieces)


def observed_usage(usage: Any) -> dict[str, int]:
    """Normalize an observed usage mapping, returning ``{}`` when absent."""
    if not isinstance(usage, dict):
        return {}
    result: dict[str, int] = {}
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")
    for key, value in (
        ("prompt_tokens", prompt),
        ("completion_tokens", completion),
        ("total_tokens", total),
    ):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            result[key] = int(value)
    return result


def has_observed_usage(usage: Any) -> bool:
    return bool(observed_usage(usage))


def settle_stream_usage(
    body: dict[str, Any],
    completion_text: str,
    usage: Any,
    *,
    cancelled: bool = False,
    failed: bool = False,
) -> tuple[dict[str, int], dict[str, Any]]:
    """Return ``(usage, metadata)`` for stream settlement.

    Uses provider-reported usage when present; otherwise estimates prompt
    tokens from the request and completion tokens from the streamed deltas.
    """
    raw = observed_usage(usage)
    prompt = int(raw.get("prompt_tokens") or 0)
    completion = int(raw.get("completion_tokens") or 0)
    total = int(raw.get("total_tokens") or 0)
    estimated = False
    if total <= 0 and prompt <= 0 and completion <= 0:
        estimated = True
        prompt = estimate_prompt_tokens(body)
        completion = estimate_completion_tokens(completion_text)
        total = prompt + completion
    else:
        if total <= 0:
            total = prompt + completion
        elif prompt <= 0 and completion <= 0:
            # Provider reported a total only; settlement derives completion.
            pass
        elif prompt <= 0 and total > completion:
            prompt = total - completion
        elif completion <= 0 and total > prompt:
            completion = total - prompt
    metadata: dict[str, Any] = {"stream": True}
    if estimated:
        metadata["estimated"] = True
    if cancelled:
        metadata["cancelled"] = True
    if failed:
        metadata["upstream_failed"] = True
    return (
        {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
        },
        metadata,
    )


def response_usage_headers(route: Any, usage: Any) -> dict[str, str]:
    """Response headers exposing usage and route-priced cost for unary replies.

    Streaming responses commit headers before terminal usage is known, so
    these headers are only emitted for non-streaming responses.
    """
    if not isinstance(usage, dict) or not usage:
        return {}
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
    except (TypeError, ValueError):
        return {}
    headers = {
        "x-og-tokens-prompt": str(prompt),
        "x-og-tokens-completion": str(completion),
        "x-og-tokens-total": str(total),
    }
    if route is not None:
        input_price = float(getattr(route, "input_price_per_1k", 0.0) or 0.0)
        output_price = float(getattr(route, "output_price_per_1k", 0.0) or 0.0)
        cost = (prompt / 1000.0) * input_price + (completion / 1000.0) * output_price
        headers["x-og-cost-usd"] = f"{round(cost, 8):.8f}"
    return headers
