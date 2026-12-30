"""Shared canonical request/response helpers for the dialect adapters.

The canonical internal request shape is the OpenAI Chat Completions
request body already consumed by the provider adapters and routing
layer. Dialect parsers validate their wire format, validate roles/tools
and translate into that shape while recording ``field_map`` entries so
fidelity refusals and ``x-og-degradation`` reports name the caller's
fields.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from opengateway.errors import GatewayError, InvalidRequestError

Dialect = Literal["openai", "responses", "anthropic", "gemini"]


@dataclass
class DialectRequest:
    """One parsed client request ready for shared validation and dispatch."""

    dialect: Dialect
    model: str
    chat_body: dict[str, Any]
    stream: bool
    field_map: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    trace_body: dict[str, Any] = field(default_factory=dict)
    response_dialect: str = "openai"
    count_tokens: bool = False


def error_param(message: str, param: str | None = None) -> InvalidRequestError:
    return InvalidRequestError(message, param=param)


def require_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise error_param(f"missing or empty field: {field_name}", field_name)
    return value


def validate_positive_int(value: Any, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise error_param(f"{field_name} must be a positive integer", field_name)
    return value


def normalize_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    if total <= 0:
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def response_text_from_chat(envelope: dict[str, Any]) -> str | None:
    choices = envelope.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                pieces = []
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        pieces.append(part["text"])
                return "".join(pieces)
    return None


def tool_calls_from_chat(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return []
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return []
    raw = message.get("tool_calls")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def finish_reason_from_chat(envelope: dict[str, Any]) -> str | None:
    choices = envelope.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if isinstance(reason, str):
            return reason
    return None


def estimate_input_tokens(body: dict[str, Any]) -> int:
    """Deterministic ``chars / 4`` prompt estimate shared by count routes."""
    payload = {
        "messages": body.get("messages", []),
        "system": body.get("system"),
        "tools": body.get("tools", []),
    }
    try:
        chars = len(json.dumps(payload, separators=(",", ":"), default=str))
    except (TypeError, ValueError):
        chars = 0
    return max(1, chars // 4)


def parse_chat_chunk(chunk: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(chunk)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


class ChatStreamAccumulator:
    """Accumulate upstream Chat Completions chunks for dialect translation."""

    def __init__(self) -> None:
        self.content: list[str] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.usage: dict[str, int] = {}
        self.model: str | None = None
        self.chunk_id: str | None = None

    @property
    def text(self) -> str:
        return "".join(self.content)

    def feed(self, chunk: str) -> dict[str, Any] | None:
        payload = parse_chat_chunk(chunk)
        if payload is None:
            return None
        if isinstance(payload.get("model"), str):
            self.model = payload["model"]
        if isinstance(payload.get("id"), str):
            self.chunk_id = payload["id"]
        usage = payload.get("usage")
        if isinstance(usage, dict) and usage:
            self.usage = normalize_usage(usage)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return payload
        choice = choices[0]
        if not isinstance(choice, dict):
            return payload
        reason = choice.get("finish_reason")
        if isinstance(reason, str) and reason:
            self.finish_reason = reason
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            message = choice.get("message")
            if isinstance(message, dict):
                # Some test adapters/yupstreams emit a full message once.
                content = message.get("content")
                if isinstance(content, str) and content:
                    self.content.append(content)
                for raw_call in message.get("tool_calls") or []:
                    if isinstance(raw_call, dict):
                        idx = int(raw_call.get("index", 0))
                        entry = self.tool_calls.setdefault(
                            idx, {"id": None, "name": "", "arguments": ""}
                        )
                        if isinstance(raw_call.get("id"), str):
                            entry["id"] = raw_call["id"]
                        fn = raw_call.get("function")
                        if isinstance(fn, dict):
                            if isinstance(fn.get("name"), str):
                                entry["name"] = fn["name"]
                            if isinstance(fn.get("arguments"), str):
                                entry["arguments"] += fn["arguments"]
            return payload
        content = delta.get("content")
        if isinstance(content, str) and content:
            self.content.append(content)
        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    continue
                idx = raw_call.get("index", 0)
                try:
                    idx = int(idx)
                except (TypeError, ValueError):
                    idx = 0
                entry = self.tool_calls.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                if isinstance(raw_call.get("id"), str) and raw_call["id"]:
                    entry["id"] = raw_call["id"]
                fn = raw_call.get("function")
                if isinstance(fn, dict):
                    if isinstance(fn.get("name"), str) and fn["name"]:
                        entry["name"] = fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        entry["arguments"] += fn["arguments"]
        return payload

    def tool_call_list(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for idx in sorted(self.tool_calls):
            entry = self.tool_calls[idx]
            call_id = entry.get("id") or f"call_{idx}"
            result.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": entry.get("name") or "",
                        "arguments": entry.get("arguments") or "",
                    },
                }
            )
        return result


def content_text_from_blocks(blocks: Any, *, block_type: str = "text") -> str:
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    pieces: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            pieces.append(block)
        elif isinstance(block, dict) and block.get("type") in {
            block_type,
            "input_text",
            "output_text",
        }:
            text = block.get("text")
            if isinstance(text, str):
                pieces.append(text)
    return "\n".join(pieces)


def parse_json_object_body(
    raw: bytes, *, empty_message: str = "empty request body"
) -> dict[str, Any]:
    from opengateway.errors import InvalidJsonError

    if not raw:
        raise InvalidJsonError(empty_message)
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return payload


def error_response_headers(error: GatewayError) -> list[list[str]]:
    from opengateway.errors import retry_headers

    return [[name, value] for name, value in retry_headers(error).items()]
