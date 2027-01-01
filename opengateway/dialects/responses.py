"""OpenAI Responses API dialect adapter (issue #128)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from opengateway.dialects.common import (
    ChatStreamAccumulator,
    DialectRequest,
    error_param,
    finish_reason_from_chat,
    normalize_usage,
    response_text_from_chat,
    tool_calls_from_chat,
    validate_positive_int,
)
from opengateway.errors import GatewayError, stream_error_frame

_ALLOWED_FIELDS = {
    "model",
    "background",
    "include",
    "input",
    "instructions",
    "max_output_tokens",
    "max_tool_calls",
    "metadata",
    "parallel_tool_calls",
    "previous_response_id",
    "prompt",
    "prompt_cache_key",
    "prompt_cache_retention",
    "reasoning",
    "safety_identifier",
    "service_tier",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "text",
    "tool_choice",
    "tools",
    "top_logprobs",
    "top_p",
    "truncation",
    "user",
}


def parse_responses_request(payload: dict[str, Any]) -> DialectRequest:
    unknown = sorted(set(payload) - _ALLOWED_FIELDS)
    if unknown:
        raise error_param(f"unsupported field: {unknown[0]}", unknown[0])
    if payload.get("background") not in (None, False):
        raise error_param("background mode is not supported", "background")
    if payload.get("prompt") is not None:
        raise error_param("prompt templates are not supported", "prompt")

    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise error_param("missing or empty field: model", "model")
    if "input" not in payload:
        raise error_param("missing or empty field: input", "input")
    messages = _parse_input(payload.get("input"))

    instructions = payload.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        raise error_param("instructions must be a string", "instructions")

    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise error_param("stream must be a boolean", "stream")
    store = payload.get("store", True)
    if not isinstance(store, bool):
        raise error_param("store must be a boolean", "store")
    previous_response_id = payload.get("previous_response_id")
    if previous_response_id is not None and (
        not isinstance(previous_response_id, str) or not previous_response_id
    ):
        raise error_param("previous_response_id must be a non-empty string", "previous_response_id")

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
    }
    field_map: dict[str, str] = {"messages": "input"}

    if instructions is not None and instructions:
        body.setdefault("messages", []).insert(0, {"role": "system", "content": instructions})
        # instructions are re-applied before every request; stored history
        # excludes this per-response system message.
    for name in ("temperature", "top_p", "parallel_tool_calls"):
        if name in payload and payload[name] is not None:
            body[name] = payload[name]
    if payload.get("max_output_tokens") is not None:
        body["max_tokens"] = validate_positive_int(
            payload["max_output_tokens"], "max_output_tokens"
        )
        field_map["max_tokens"] = "max_output_tokens"

    if payload.get("tools") is not None:
        body["tools"] = _parse_tools(payload["tools"])
        field_map["tools"] = "tools"
        field_map["tool_choice"] = "tool_choice"
    if payload.get("tool_choice") is not None:
        body["tool_choice"] = _parse_tool_choice(payload["tool_choice"])

    reasoning = payload.get("reasoning")
    if reasoning is not None:
        if not isinstance(reasoning, dict):
            raise error_param("reasoning must be an object", "reasoning")
        effort = reasoning.get("effort")
        if effort is not None and not isinstance(effort, str):
            raise error_param("reasoning.effort must be a string", "reasoning")
        if effort or reasoning:
            body["reasoning_effort"] = effort or "medium"
            field_map["reasoning_effort"] = "reasoning"
            field_map["reasoning"] = "reasoning"

    if payload.get("text") is not None:
        text_config = payload["text"]
        if not isinstance(text_config, dict):
            raise error_param("text must be an object", "text")
        unknown_text = sorted(set(text_config) - {"format", "verbosity"})
        if unknown_text:
            raise error_param(f"unsupported field: text.{unknown_text[0]}", "text")
        fmt = text_config.get("format")
        if fmt is not None:
            response_format = _parse_text_format(fmt)
            if response_format is not None:
                body["response_format"] = response_format
                field_map["response_format"] = "text.format"

    metadata = {
        "response_id": _new_response_id(),
        "instructions": instructions,
        "store": store,
        "previous_response_id": previous_response_id,
        "input_messages": _input_only_messages(payload.get("input")),
        "reasoning": reasoning,
        "text": payload.get("text"),
        "max_output_tokens": payload.get("max_output_tokens"),
        "tools": payload.get("tools"),
        "tool_choice": payload.get("tool_choice"),
        "parallel_tool_calls": payload.get("parallel_tool_calls"),
        "temperature": payload.get("temperature"),
        "top_p": payload.get("top_p"),
        "truncation": payload.get("truncation"),
        "metadata": payload.get("metadata"),
    }
    return DialectRequest(
        dialect="responses",
        model=model,
        chat_body=body,
        stream=stream,
        field_map=field_map,
        metadata=metadata,
        trace_body=payload,
        response_dialect="openai",
    )


def _input_only_messages(raw_input: Any) -> list[dict[str, Any]]:
    if isinstance(raw_input, str):
        return [{"role": "user", "content": raw_input}]
    if isinstance(raw_input, list):
        # Parse again without instructions; instructions are applied per turn.
        return _parse_input(raw_input)
    return []


def _parse_input(raw_input: Any) -> list[dict[str, Any]]:
    if isinstance(raw_input, str):
        if not raw_input:
            raise error_param("missing or empty field: input", "input")
        return [{"role": "user", "content": raw_input}]
    if not isinstance(raw_input, list) or not raw_input:
        raise error_param("input must be a string or non-empty item array", "input")
    messages: list[dict[str, Any]] = []
    for item in raw_input:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            raise error_param("input items must be objects or strings", "input")
        item_type = item.get("type")
        if item_type in {"function_call", "function_call_output"}:
            if item_type == "function_call":
                call_id = item.get("call_id") or item.get("id")
                name = item.get("name")
                arguments = item.get("arguments", "{}")
                if not isinstance(name, str) or not name:
                    raise error_param("function_call item needs a name", "input")
                call = {
                    "id": str(call_id or f"call_{uuid.uuid4().hex[:12]}"),
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": arguments
                        if isinstance(arguments, str)
                        else json.dumps(arguments),
                    },
                }
                if messages and messages[-1].get("role") == "assistant":
                    messages[-1].setdefault("tool_calls", []).append(call)
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
            else:
                call_id = item.get("call_id") or item.get("id")
                if not isinstance(call_id, str) or not call_id:
                    raise error_param("function_call_output item needs call_id", "input")
                output = item.get("output")
                content = output if isinstance(output, str) else json.dumps(output, default=str)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
            continue
        if item_type == "reasoning":
            continue
        if item_type is not None and item_type not in {"message", "input_text", "input_image"}:
            raise error_param(f"unsupported input item type: {item_type}", "input")
        role = item.get("role", "user")
        if item_type in {"message", "input_text", "input_image"}:
            role = item.get("role", "user")
        if role not in {"user", "assistant", "system", "developer"}:
            raise error_param(f"unsupported input role: {role}", "input")
        if role == "developer":
            role = "system"
        content = _parse_content(item.get("content", ""), role)
        messages.append({"role": role, "content": content})
    if not messages:
        raise error_param("missing or empty field: input", "input")
    return messages


def _parse_content(content: Any, role: str) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise error_param("message content must be a string or array", "input")
    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            raise error_param("content parts must be objects", "input")
        part_type = part.get("type")
        if part_type in {"input_text", "text", "output_text"}:
            text = part.get("text")
            if not isinstance(text, str):
                raise error_param("text content part needs text", "input")
            parts.append({"type": "text", "text": text})
        elif part_type in {"input_image", "image_url"}:
            raw_url = part.get("image_url", part.get("url"))
            if isinstance(raw_url, dict):
                raw_url = raw_url.get("url")
            if not isinstance(raw_url, str) or not raw_url:
                raise error_param("input_image needs an image_url or url", "input")
            parts.append({"type": "image_url", "image_url": {"url": raw_url}})
        elif part_type in {"input_file", "file"}:
            file_value = (
                part.get("file")
                if isinstance(part.get("file"), dict)
                else {
                    "file_id": part.get("file_id") or part.get("file_url") or part.get("filename")
                }
            )
            parts.append({"type": "file", "file": file_value})
        elif part_type == "refusal":
            relief = part.get("refusal")
            if isinstance(relief, str):
                parts.append({"type": "text", "text": relief})
        else:
            raise error_param(f"unsupported content part type: {part_type}", "input")
    if all(part.get("type") == "text" for part in parts):
        return "\n".join(str(part["text"]) for part in parts)
    return parts


def _parse_tools(raw_tools: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tools, list):
        raise error_param("tools must be an array", "tools")
    tools: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            raise error_param("tools entries must be objects", "tools")
        tool_type = tool.get("type", "function")
        if tool_type == "function":
            raw_fn = tool.get("function")
            fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else tool
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                raise error_param("function tool needs a name", "tools")
            function: dict[str, Any] = {
                "name": name,
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
            }
            if isinstance(fn.get("description"), str):
                function["description"] = fn["description"]
            if isinstance(fn.get("strict"), bool):
                function["strict"] = fn["strict"]
            tools.append({"type": "function", "function": function})
        elif isinstance(tool_type, str) and tool_type.startswith("web_search"):
            tools.append({"type": "web_search"})
        else:
            raise error_param(f"unsupported tool type: {tool_type}", "tools")
    return tools


def _parse_tool_choice(raw_choice: Any) -> Any:
    if isinstance(raw_choice, str):
        if raw_choice not in {"auto", "none", "required"}:
            raise error_param(f"unsupported tool_choice: {raw_choice}", "tool_choice")
        return raw_choice
    if not isinstance(raw_choice, dict):
        raise error_param("tool_choice must be a string or object", "tool_choice")
    choice_type = raw_choice.get("type")
    if choice_type == "function":
        raw_fn = raw_choice.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else raw_choice
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            raise error_param("tool_choice function needs a name", "tool_choice")
        return {"type": "function", "function": {"name": name}}
    if isinstance(choice_type, str) and choice_type.startswith("web_search"):
        return {"type": "web_search"}
    if choice_type in {"auto", "none", "required"}:
        return choice_type
    raise error_param(f"unsupported tool_choice type: {choice_type}", "tool_choice")


def _parse_text_format(raw_format: Any) -> dict[str, Any] | None:
    if not isinstance(raw_format, dict):
        raise error_param("text.format must be an object", "text.format")
    fmt_type = raw_format.get("type")
    if fmt_type == "text":
        return None
    if fmt_type == "json_object":
        return {"type": "json_object"}
    if fmt_type == "json_schema":
        schema = raw_format.get("schema")
        if schema is None:
            nested_raw = raw_format.get("json_schema")
            if isinstance(nested_raw, dict):
                schema = nested_raw.get("schema")
                name = nested_raw.get("name")
                strict = nested_raw.get("strict")
            else:
                name = raw_format.get("name")
                strict = raw_format.get("strict")
        else:
            name = raw_format.get("name")
            strict = raw_format.get("strict")
        if not isinstance(schema, dict):
            raise error_param("json_schema format needs a schema object", "text.format")
        json_schema: dict[str, Any] = {
            "name": name if isinstance(name, str) and name else "response",
            "schema": schema,
        }
        if isinstance(strict, bool):
            json_schema["strict"] = strict
        return {"type": "json_schema", "json_schema": json_schema}
    if fmt_type == "grammar":
        grammar = raw_format.get("grammar", raw_format)
        return {"type": "grammar", "grammar": grammar}
    raise error_param(f"unsupported text.format type: {fmt_type}", "text.format")


# ── Response serialisation ──────────────────────────────────────────────────


def _new_response_id() -> str:
    return f"resp_{uuid.uuid4().hex}"


def _usage_payload(usage: Any) -> dict[str, Any]:
    normalized = normalize_usage(usage)
    return {
        "input_tokens": normalized["prompt_tokens"],
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": normalized["completion_tokens"],
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": normalized["total_tokens"],
    }


def _status_for_finish(finish_reason: str | None) -> tuple[str, dict[str, Any] | None]:
    if finish_reason == "length":
        return "incomplete", {"reason": "max_output_tokens"}
    if finish_reason == "content_filter":
        return "incomplete", {"reason": "content_filter"}
    return "completed", None


def response_object(
    *,
    response_id: str,
    model: str,
    status: str,
    output: list[dict[str, Any]],
    usage: Any,
    metadata: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    incomplete_details: dict[str, Any] | None = None,
    created_at: int | None = None,
) -> dict[str, Any]:
    meta = metadata or {}
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at if created_at is not None else int(time.time()),
        "status": status,
        "error": error,
        "incomplete_details": incomplete_details,
        "instructions": meta.get("instructions"),
        "max_output_tokens": meta.get("max_output_tokens"),
        "model": model,
        "output": output,
        "parallel_tool_calls": (
            meta.get("parallel_tool_calls")
            if isinstance(meta.get("parallel_tool_calls"), bool)
            else True
        ),
        "previous_response_id": meta.get("previous_response_id"),
        "reasoning": meta.get("reasoning"),
        "store": meta.get("store", True),
        "temperature": meta.get("temperature"),
        "text": meta.get("text") or {"format": {"type": "text"}},
        "tool_choice": meta.get("tool_choice") or "auto",
        "tools": meta.get("tools") or [],
        "top_p": meta.get("top_p"),
        "truncation": meta.get("truncation") or "disabled",
        "metadata": meta.get("metadata") or {},
        "usage": _usage_payload(usage),
    }


def message_output_item(
    text: str,
    *,
    item_id: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "id": item_id or f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "status": status,
        "role": "assistant",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
            }
        ],
    }


def function_call_output_item(tool_call: dict[str, Any]) -> dict[str, Any]:
    raw_fn = tool_call.get("function")
    fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
    return {
        "id": f"fc_{uuid.uuid4().hex}",
        "type": "function_call",
        "status": "completed",
        "call_id": str(tool_call.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
        "name": str(fn.get("name") or ""),
        "arguments": str(fn.get("arguments") or ""),
    }


def response_from_chat(
    envelope: dict[str, Any],
    request: DialectRequest,
    *,
    response_id: str | None = None,
) -> dict[str, Any]:
    output: list[dict[str, Any]] = []
    text = response_text_from_chat(envelope)
    if text:
        output.append(message_output_item(text))
    for tool_call in tool_calls_from_chat(envelope):
        output.append(function_call_output_item(tool_call))
    status, incomplete = _status_for_finish(finish_reason_from_chat(envelope))
    return response_object(
        response_id=response_id or str(request.metadata.get("response_id") or _new_response_id()),
        model=request.model,
        status=status,
        output=output,
        usage=envelope.get("usage") or {},
        metadata=request.metadata,
        incomplete_details=incomplete,
    )


def history_message_from_chat(envelope: dict[str, Any]) -> dict[str, Any] | None:
    text = response_text_from_chat(envelope)
    calls = tool_calls_from_chat(envelope)
    if not text and not calls:
        return None
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = calls
    return message


# ── Streaming ───────────────────────────────────────────────────────────────


def _frame(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


class ResponsesStreamTranslator:
    def __init__(self, request: DialectRequest, response_id: str | None = None) -> None:
        self.request = request
        self.response_id = response_id or str(
            request.metadata.get("response_id") or _new_response_id()
        )
        self.accumulator = ChatStreamAccumulator()
        self.sequence = 0
        self._started = False
        self._message_item_id = f"msg_{uuid.uuid4().hex}"
        self._tool_item_ids: dict[int, str] = {}
        self._tool_output_indices: dict[int, int] = {}
        self._open_tool_indices: set[int] = set()

    def _event(self, event_type: str, payload: dict[str, Any]) -> str:
        body = {"type": event_type, "sequence_number": self.sequence, **payload}
        self.sequence += 1
        return _frame(event_type, body)

    def start(self) -> list[str]:
        if self._started:
            return []
        self._started = True
        in_progress = response_object(
            response_id=self.response_id,
            model=self.request.model,
            status="in_progress",
            output=[],
            usage={},
            metadata=self.request.metadata,
        )
        created = self._event("response.created", {"response": in_progress})
        progress = self._event("response.in_progress", {"response": in_progress})
        return [created, progress]

    def feed(self, chunk: str) -> list[str]:
        payload = self.accumulator.feed(chunk)
        if payload is None:
            return []
        frames: list[str] = []
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return frames
        choice = choices[0] if isinstance(choices[0], dict) else {}
        raw_delta = choice.get("delta")
        delta: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}

        text = delta.get("content")
        if isinstance(text, str) and text:
            if not hasattr(self, "_message_opened"):
                self._message_opened = True
                item = message_output_item("", item_id=self._message_item_id, status="in_progress")
                frames.append(
                    self._event(
                        "response.output_item.added",
                        {"output_index": 0, "item": item},
                    )
                )
                frames.append(
                    self._event(
                        "response.content_part.added",
                        {
                            "item_id": self._message_item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        },
                    )
                )
            frames.append(
                self._event(
                    "response.output_text.delta",
                    {
                        "item_id": self._message_item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": text,
                        "logprobs": [],
                    },
                )
            )

        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    continue
                try:
                    index = int(raw_call.get("index", 0))
                except (TypeError, ValueError):
                    index = 0
                raw_fn = raw_call.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                if index not in self._open_tool_indices:
                    self._open_tool_indices.add(index)
                    item_id = f"fc_{uuid.uuid4().hex}"
                    self._tool_item_ids[index] = item_id
                    output_index = (1 if getattr(self, "_message_opened", False) else 0) + len(
                        self._tool_output_indices
                    )
                    self._tool_output_indices[index] = output_index
                    item = {
                        "id": item_id,
                        "type": "function_call",
                        "status": "in_progress",
                        "call_id": str(raw_call.get("id") or f"call_{index}"),
                        "name": str(fn.get("name") or ""),
                        "arguments": "",
                    }
                    frames.append(
                        self._event(
                            "response.output_item.added",
                            {"output_index": output_index, "item": item},
                        )
                    )
                if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                    frames.append(
                        self._event(
                            "response.function_call_arguments.delta",
                            {
                                "item_id": self._tool_item_ids[index],
                                "output_index": self._tool_output_indices.get(index, index),
                                "delta": fn["arguments"],
                            },
                        )
                    )
        return frames

    def finish(self) -> list[str]:
        frames: list[str] = []
        acc = self.accumulator
        if not self._started:
            frames.extend(self.start())
        status, incomplete = _status_for_finish(acc.finish_reason)
        output: list[dict[str, Any]] = []
        if getattr(self, "_message_opened", False):
            text = acc.text
            frames.append(
                self._event(
                    "response.output_text.done",
                    {
                        "item_id": self._message_item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "text": text,
                        "logprobs": [],
                    },
                )
            )
            frames.append(
                self._event(
                    "response.content_part.done",
                    {
                        "item_id": self._message_item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": text, "annotations": []},
                    },
                )
            )
            item = message_output_item(text, item_id=self._message_item_id)
            output.append(item)
            frames.append(
                self._event("response.output_item.done", {"output_index": 0, "item": item})
            )
        elif acc.text:
            item = message_output_item(acc.text)
            output.append(item)
            frames.append(
                self._event("response.output_item.added", {"output_index": 0, "item": item})
            )
            frames.append(
                self._event("response.output_item.done", {"output_index": 0, "item": item})
            )

        tool_calls = acc.tool_call_list()
        tool_indices = sorted(acc.tool_calls)
        for _position, (index, tool_call) in enumerate(zip(tool_indices, tool_calls, strict=False)):
            if index in self._tool_output_indices:
                output_index = self._tool_output_indices[index]
            else:
                output_index = (1 if getattr(self, "_message_opened", False) else 0) + len(
                    self._tool_output_indices
                )
                self._tool_output_indices[index] = output_index
            item = function_call_output_item(tool_call)
            item_id = self._tool_item_ids.get(index, item["id"])
            item["id"] = item_id
            if index not in self._open_tool_indices:
                self._open_tool_indices.add(index)
                self._tool_item_ids[index] = item_id
                frames.append(
                    self._event(
                        "response.output_item.added",
                        {"output_index": output_index, "item": item},
                    )
                )
            frames.append(
                self._event(
                    "response.function_call_arguments.done",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "arguments": item["arguments"],
                    },
                )
            )
            frames.append(
                self._event(
                    "response.output_item.done", {"output_index": output_index, "item": item}
                )
            )
            output.append(item)

        final = response_object(
            response_id=self.response_id,
            model=self.request.model,
            status=status,
            output=output,
            usage=acc.usage,
            metadata=self.request.metadata,
            incomplete_details=incomplete,
        )
        event_name = "response.completed" if status == "completed" else "response.incomplete"
        frames.append(self._event(event_name, {"response": final}))
        return frames

    def error(self, error: GatewayError) -> str:
        return stream_error_frame(error, "responses")

    def failed(self, error: GatewayError, response_id: str | None = None) -> list[str]:
        failed_response = response_object(
            response_id=response_id or self.response_id,
            model=self.request.model,
            status="failed",
            output=[],
            usage=self.accumulator.usage,
            metadata=self.request.metadata,
            error={
                "code": error.code,
                "message": error.message,
                "param": error.param,
            },
        )
        return [
            self._event("response.failed", {"response": failed_response}),
            self.error(error),
        ]

    def history_message(self) -> dict[str, Any] | None:
        acc = self.accumulator
        calls = acc.tool_call_list()
        if not acc.text and not calls:
            return None
        message: dict[str, Any] = {"role": "assistant", "content": acc.text or None}
        if calls:
            message["tool_calls"] = calls
        return message


def responses_error_envelope(error: GatewayError) -> dict[str, Any]:
    from opengateway.errors import openai_error_body

    return openai_error_body(error)
