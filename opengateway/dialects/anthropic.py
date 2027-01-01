"""Anthropic Messages API dialect adapter (issue #129)."""

from __future__ import annotations

import json
import uuid
from typing import Any

from opengateway.dialects.common import (
    ChatStreamAccumulator,
    DialectRequest,
    content_text_from_blocks,
    error_param,
    finish_reason_from_chat,
    normalize_usage,
    response_text_from_chat,
    tool_calls_from_chat,
    validate_positive_int,
)
from opengateway.errors import (
    GatewayError,
    anthropic_error_body,
    stream_error_frame,
)

_ALLOWED_FIELDS = {
    "model",
    "messages",
    "max_tokens",
    "system",
    "temperature",
    "top_p",
    "top_k",
    "stop_sequences",
    "stream",
    "tools",
    "tool_choice",
    "thinking",
    "output_config",
    "metadata",
    "service_tier",
}


def parse_anthropic_request(
    payload: dict[str, Any], *, count_tokens: bool = False
) -> DialectRequest:
    unknown = sorted(set(payload) - _ALLOWED_FIELDS)
    if unknown:
        raise error_param(f"unsupported field: {unknown[0]}", unknown[0])
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise error_param("missing or empty field: model", "model")
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise error_param("missing or empty field: messages", "messages")

    messages = _parse_messages(raw_messages)
    field_map: dict[str, str] = {"messages": "messages"}
    system = payload.get("system")
    system_text = _parse_system(system)
    if system_text:
        messages.insert(0, {"role": "system", "content": system_text})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": bool(payload.get("stream", False)) and not count_tokens,
    }
    if not isinstance(payload.get("stream", False), bool):
        raise error_param("stream must be a boolean", "stream")
    if count_tokens:
        body["stream"] = False

    max_tokens = payload.get("max_tokens")
    if max_tokens is None:
        if not count_tokens:
            raise error_param("missing or empty field: max_tokens", "max_tokens")
    else:
        body["max_tokens"] = validate_positive_int(max_tokens, "max_tokens")

    if payload.get("temperature") is not None:
        body["temperature"] = payload["temperature"]
    if payload.get("top_p") is not None:
        body["top_p"] = payload["top_p"]
    if payload.get("top_k") is not None:
        top_k = validate_positive_int(payload["top_k"], "top_k")
        body["top_k"] = top_k
    if payload.get("stop_sequences") is not None:
        stops = payload["stop_sequences"]
        if not isinstance(stops, list) or not all(isinstance(s, str) for s in stops):
            raise error_param("stop_sequences must be an array of strings", "stop_sequences")
        body["stop"] = list(stops)

    if payload.get("tools") is not None:
        body["tools"] = _parse_tools(payload["tools"])
        field_map["tools"] = "tools"
        field_map["tool_choice"] = "tool_choice"
        field_map["parallel_tool_calls"] = "tool_choice.disable_parallel_tool_use"
    if payload.get("tool_choice") is not None:
        choice, parallel = _parse_tool_choice(payload["tool_choice"])
        body["tool_choice"] = choice
        if parallel is not None:
            body["parallel_tool_calls"] = parallel

    reasoning_source: str | None = None
    thinking = payload.get("thinking")
    if thinking is not None:
        effort = _parse_thinking(thinking)
        if effort is not None:
            body["reasoning_effort"] = effort
            field_map["reasoning_effort"] = "thinking"
            reasoning_source = "thinking"
    output_config = payload.get("output_config")
    if output_config is not None:
        response_format, effort = _parse_output_config(output_config)
        if response_format is not None:
            body["response_format"] = response_format
            field_map["response_format"] = "output_config.format"
        if effort is not None:
            body["reasoning_effort"] = effort
            field_map["reasoning_effort"] = "output_config.effort"
            reasoning_source = "output_config"

    metadata = {
        "max_tokens": max_tokens,
        "system": system,
        "thinking": thinking,
        "output_config": output_config,
        "reasoning_source": reasoning_source,
        "stop_sequences": payload.get("stop_sequences"),
    }
    return DialectRequest(
        dialect="anthropic",
        model=model,
        chat_body=body,
        stream=bool(body["stream"]),
        field_map=field_map,
        metadata=metadata,
        trace_body=payload,
        response_dialect="anthropic",
        count_tokens=count_tokens,
    )


def _parse_system(system: Any) -> str | None:
    if system is None:
        return None
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        pieces: list[str] = []
        for block in system:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise error_param("system text block needs text", "system")
                pieces.append(text)
            else:
                raise error_param("system blocks must be text blocks", "system")
        return "\n".join(pieces)
    raise error_param("system must be a string or array of text blocks", "system")


def _parse_messages(raw_messages: list[Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for raw in raw_messages:
        if not isinstance(raw, dict):
            raise error_param("messages entries must be objects", "messages")
        role = raw.get("role")
        if role not in {"user", "assistant"}:
            raise error_param(f"unsupported message role: {role}", "messages")
        if "content" not in raw:
            raise error_param("message missing content", "messages")
        content = raw["content"]
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list) or not content:
            raise error_param("message content must be a string or non-empty array", "messages")
        text_parts: list[str] = []
        rich_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_messages: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                raise error_param("content blocks must be objects", "messages")
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise error_param("text block needs text", "messages")
                text_parts.append(text)
                rich_parts.append({"type": "text", "text": text})
            elif block_type == "image":
                source = block.get("source")
                if not isinstance(source, dict):
                    raise error_param("image block needs source", "messages")
                url = _image_source_url(source)
                rich_parts.append({"type": "image_url", "image_url": {"url": url}})
            elif block_type == "document":
                source = block.get("source")
                if not isinstance(source, dict):
                    raise error_param("document block needs source", "messages")
                file_info = {
                    "file_id": source.get("file_id")
                    or source.get("url")
                    or source.get("data")
                    or "document"
                }
                rich_parts.append({"type": "file", "file": file_info})
            elif block_type == "tool_use":
                if role != "assistant":
                    raise error_param(
                        "tool_use blocks are only valid in assistant messages", "messages"
                    )
                call_id = block.get("id")
                name = block.get("name")
                if not isinstance(name, str) or not name:
                    raise error_param("tool_use block needs name", "messages")
                tool_input = block.get("input", {})
                tool_calls.append(
                    {
                        "id": str(call_id or f"toolu_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(tool_input, default=str),
                        },
                    }
                )
            elif block_type == "tool_result":
                tool_use_id = block.get("tool_use_id")
                if not isinstance(tool_use_id, str) or not tool_use_id:
                    raise error_param("tool_result block needs tool_use_id", "messages")
                result_content = block.get("content", "")
                if isinstance(result_content, str):
                    text_content = result_content
                elif isinstance(result_content, list):
                    text_content = content_text_from_blocks(result_content)
                else:
                    text_content = json.dumps(result_content, default=str)
                tool_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_use_id,
                        "content": text_content,
                    }
                )
            elif block_type in {"thinking", "redacted_thinking"}:
                if role != "assistant":
                    raise error_param(
                        "thinking blocks are only valid in assistant messages", "messages"
                    )
            else:
                raise error_param(f"unsupported content block type: {block_type}", "messages")

        for tool_message in tool_messages:
            messages.append(tool_message)
        if role == "assistant":
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts) if text_parts else None,
            }
            if tool_calls:
                message["tool_calls"] = tool_calls
            if message["content"] is not None or tool_calls:
                messages.append(message)
        else:
            if rich_parts:
                if all(part.get("type") == "text" for part in rich_parts):
                    messages.append({"role": "user", "content": "\n".join(text_parts)})
                else:
                    messages.append({"role": "user", "content": rich_parts})
            elif text_parts:
                messages.append({"role": "user", "content": "\n".join(text_parts)})
    if not messages:
        raise error_param("missing or empty field: messages", "messages")
    return messages


def _image_source_url(source: dict[str, Any]) -> str:
    source_type = source.get("type")
    if source_type == "base64":
        media_type = source.get("media_type")
        data = source.get("data")
        if not isinstance(media_type, str) or not isinstance(data, str):
            raise error_param("base64 image source needs media_type and data", "messages")
        return f"data:{media_type};base64,{data}"
    if source_type == "url":
        url = source.get("url")
        if isinstance(url, str) and url:
            return url
    raise error_param("unsupported image source", "messages")


def _parse_tools(raw_tools: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tools, list):
        raise error_param("tools must be an array", "tools")
    tools: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            raise error_param("tools entries must be objects", "tools")
        tool_type = tool.get("type")
        if isinstance(tool_type, str) and tool_type.startswith("web_search"):
            tools.append({"type": "web_search"})
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            raise error_param("tool needs a name", "tools")
        if isinstance(tool_type, str) and tool_type not in {"custom", "function"}:
            # Documented server/built-in tools without a function schema.
            raise error_param(f"unsupported tool type: {tool_type}", "tools")
        schema = tool.get("input_schema")
        if schema is None:
            schema = {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            raise error_param("tool input_schema must be an object", "tools")
        function: dict[str, Any] = {"name": name, "parameters": schema}
        if isinstance(tool.get("description"), str):
            function["description"] = tool["description"]
        tools.append({"type": "function", "function": function})
    return tools


def _parse_tool_choice(raw_choice: Any) -> tuple[Any, bool | None]:
    if not isinstance(raw_choice, dict):
        raise error_param("tool_choice must be an object", "tool_choice")
    choice_type = raw_choice.get("type")
    parallel: bool | None = None
    if isinstance(raw_choice.get("disable_parallel_tool_use"), bool):
        parallel = not raw_choice["disable_parallel_tool_use"]
    if choice_type == "auto":
        return "auto", parallel
    if choice_type == "any":
        return "required", parallel
    if choice_type == "none":
        return "none", parallel
    if choice_type == "tool":
        name = raw_choice.get("name")
        if not isinstance(name, str) or not name:
            raise error_param("tool_choice type tool needs name", "tool_choice")
        return {"type": "function", "function": {"name": name}}, parallel
    raise error_param(f"unsupported tool_choice type: {choice_type}", "tool_choice")


def _parse_thinking(thinking: Any) -> str | None:
    if not isinstance(thinking, dict):
        raise error_param("thinking must be an object", "thinking")
    thinking_type = thinking.get("type")
    if thinking_type == "disabled":
        return None
    if thinking_type == "adaptive":
        return "medium"
    if thinking_type != "enabled":
        raise error_param(f"unsupported thinking type: {thinking_type}", "thinking")
    budget = thinking.get("budget_tokens")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        raise error_param("thinking.budget_tokens must be a positive integer", "thinking")
    if budget < 2048:
        return "low"
    if budget < 8192:
        return "medium"
    return "high"


def _parse_output_config(config: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(config, dict):
        raise error_param("output_config must be an object", "output_config")
    unknown = sorted(set(config) - {"format", "effort"})
    if unknown:
        raise error_param(f"unsupported field: output_config.{unknown[0]}", "output_config")
    effort = config.get("effort")
    if effort is not None and not isinstance(effort, str):
        raise error_param("output_config.effort must be a string", "output_config")
    response_format: dict[str, Any] | None = None
    fmt = config.get("format")
    if fmt is not None:
        if not isinstance(fmt, dict):
            raise error_param("output_config.format must be an object", "output_config.format")
        fmt_type = fmt.get("type")
        if fmt_type in {"text", None}:
            response_format = None
        elif fmt_type == "json_object":
            response_format = {"type": "json_object"}
        elif fmt_type == "json_schema":
            schema = fmt.get("schema")
            if not isinstance(schema, dict):
                raise error_param("output_config.format needs schema", "output_config.format")
            name = fmt.get("name") or "response"
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": str(name), "schema": schema},
            }
        elif fmt_type == "grammar":
            response_format = {"type": "grammar", "grammar": fmt.get("grammar", fmt)}
        else:
            raise error_param(
                f"unsupported output_config.format type: {fmt_type}", "output_config.format"
            )
    return response_format, effort if isinstance(effort, str) else None


# ── Response serialisation ──────────────────────────────────────────────────


def _new_message_id() -> str:
    return f"msg_{uuid.uuid4().hex}"


def _parse_arguments(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return {"_raw": arguments}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


def anthropic_stop_reason(finish_reason: str | None) -> str:
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "function_call": "tool_use",
        "stop_sequence": "stop_sequence",
        "content_filter": "end_turn",
    }.get(finish_reason or "", "end_turn")


def anthropic_message_from_chat(
    envelope: dict[str, Any], request: DialectRequest
) -> dict[str, Any]:
    usage = normalize_usage(envelope.get("usage"))
    content: list[dict[str, Any]] = []
    text = response_text_from_chat(envelope)
    if text:
        content.append({"type": "text", "text": text})
    for call in tool_calls_from_chat(envelope):
        raw_fn = call.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
        content.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:12]}"),
                "name": str(fn.get("name") or ""),
                "input": _parse_arguments(fn.get("arguments")),
            }
        )
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": _new_message_id(),
        "type": "message",
        "role": "assistant",
        "model": request.model,
        "content": content,
        "stop_reason": anthropic_stop_reason(finish_reason_from_chat(envelope)),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


# ── Streaming ───────────────────────────────────────────────────────────────


def _sse(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


class AnthropicStreamTranslator:
    def __init__(self, request: DialectRequest, message_id: str | None = None) -> None:
        self.request = request
        self.message_id = message_id or _new_message_id()
        self.accumulator = ChatStreamAccumulator()
        self._block_open = False
        self._text_block_index = 0
        self._open_blocks: dict[str, int] = {}
        self._next_block_index = 0
        self._started = False

    def start(self) -> list[str]:
        if self._started:
            return []
        self._started = True
        message: dict[str, Any] = {
            "id": self.message_id,
            "type": "message",
            "role": "assistant",
            "model": self.request.model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }
        return [_sse("message_start", {"type": "message_start", "message": message})]

    def feed(self, chunk: str) -> list[str]:
        payload = self.accumulator.feed(chunk)
        if payload is None:
            return []
        frames: list[str] = []
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return frames
        choice: dict[str, Any] = choices[0] if isinstance(choices[0], dict) else {}
        raw_delta = choice.get("delta")
        delta: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}
        text = delta.get("content")
        if isinstance(text, str) and text:
            if not self._block_open:
                self._block_open = True
                self._text_block_index = self._next_block_index
                self._next_block_index += 1
                frames.append(
                    _sse(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": self._text_block_index,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                )
            frames.append(
                _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": self._text_block_index,
                        "delta": {"type": "text_delta", "text": text},
                    },
                )
            )
        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    continue
                try:
                    tool_index = int(raw_call.get("index", 0))
                except (TypeError, ValueError):
                    tool_index = 0
                key = f"tool:{tool_index}"
                raw_fn = raw_call.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                if key not in self._open_blocks:
                    block_index = self._next_block_index
                    self._next_block_index += 1
                    self._open_blocks[key] = block_index
                    frames.append(
                        _sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_index,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": str(raw_call.get("id") or f"toolu_{tool_index}"),
                                    "name": str(fn.get("name") or ""),
                                    "input": {},
                                },
                            },
                        )
                    )
                if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                    frames.append(
                        _sse(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": self._open_blocks[key],
                                "delta": {
                                    "type": "input_json_delta",
                                    "partial_json": fn["arguments"],
                                },
                            },
                        )
                    )
        return frames

    def finish(self) -> list[str]:
        frames: list[str] = []
        if not self._started:
            frames.extend(self.start())
        if self._block_open:
            frames.append(
                _sse(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": self._text_block_index},
                )
            )
        for block_index in sorted(self._open_blocks.values()):
            frames.append(
                _sse(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": block_index},
                )
            )
        usage = normalize_usage(self.accumulator.usage)
        frames.append(
            _sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": anthropic_stop_reason(self.accumulator.finish_reason),
                        "stop_sequence": None,
                    },
                    "usage": {
                        "input_tokens": usage["prompt_tokens"],
                        "output_tokens": usage["completion_tokens"],
                    },
                },
            )
        )
        frames.append(_sse("message_stop", {"type": "message_stop"}))
        return frames

    def error(self, error: GatewayError) -> str:
        return stream_error_frame(error, "anthropic")

    def usage(self) -> dict[str, int]:
        return normalize_usage(self.accumulator.usage)


def anthropic_error_envelope(error: GatewayError, request_id: str | None = None) -> dict[str, Any]:
    return anthropic_error_body(error, request_id)
