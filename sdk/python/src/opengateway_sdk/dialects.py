"""Dialect payload builders, response parsers and SSE stream parsers.

The SDK speaks the four documented gateway dialects (ADR-004) and uses
the same payload/response shapes when talking directly to a provider.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import Any

from .errors import error_from_payload, parse_gateway_error
from .types import (
    Completion,
    GatewayMetadata,
    Message,
    Request,
    StreamEvent,
    Tool,
    ToolCall,
    Usage,
)

DEFAULT_ANTHROPIC_MAX_TOKENS = 1024


def content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, str):
                pieces.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    pieces.append(part["text"])
                elif isinstance(part.get("content"), str):
                    pieces.append(part["content"])
        return "\n".join(pieces)
    return json.dumps(content, default=str)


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


def _args_string(arguments: Any) -> str:
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments if arguments is not None else {}, default=str)


def _structured_format(request: Request) -> tuple[str | None, dict[str, Any] | None]:
    """Return (kind, schema) for the request's structured-output setting."""

    if request.schema is not None:
        return "json_schema", request.schema
    rf = request.response_format
    if rf is None:
        return None, None
    if not isinstance(rf, dict):
        raise ValueError("response_format must be an object")
    fmt_type = rf.get("type")
    if fmt_type in (None, "object"):
        return "json_schema", rf
    if fmt_type == "text":
        return None, None
    if fmt_type == "json_object":
        return "json_object", None
    if fmt_type == "json_schema":
        nested = rf.get("json_schema")
        if isinstance(nested, dict):
            schema = nested.get("schema")
            if not isinstance(schema, dict):
                schema = rf.get("schema")
            return "json_schema", schema if isinstance(schema, dict) else None
        schema = rf.get("schema")
        return "json_schema", schema if isinstance(schema, dict) else None
    if fmt_type == "grammar":
        return "grammar", None
    raise ValueError(f"unsupported response_format type: {fmt_type}")


def _schema_name(request: Request) -> str:
    if request.schema_name:
        return request.schema_name
    rf = request.response_format
    if isinstance(rf, dict):
        nested = rf.get("json_schema")
        if isinstance(nested, dict) and isinstance(nested.get("name"), str):
            return str(nested["name"])
        if isinstance(rf.get("name"), str):
            return str(rf["name"])
    return "response"


def _system_text(request: Request) -> str:
    pieces: list[str] = []
    if request.system:
        pieces.append(request.system)
    for message in request.messages:
        if message.role == "system":
            pieces.append(content_to_text(message.content))
    return "\n\n".join(piece for piece in pieces if piece)


def _non_system_messages(request: Request) -> list[Message]:
    return [message for message in request.messages if message.role != "system"]


def _tool_list(request: Request) -> list[Tool | dict[str, Any]]:
    return list(request.tools)


def _is_web_search(tool: Tool | dict[str, Any]) -> bool:
    if not isinstance(tool, dict):
        return False
    tool_type = str(tool.get("type") or "")
    return tool_type.startswith("web_search") or "googleSearch" in tool or "google_search" in tool


def _chat_tool_choice(choice: Any) -> Any:
    if isinstance(choice, str):
        return choice
    if isinstance(choice, dict):
        name = choice.get("name")
        if name is None and isinstance(choice.get("function"), dict):
            name = choice["function"].get("name")
        if isinstance(name, str) and name:
            return {"type": "function", "function": {"name": name}}
    return choice


def _responses_tool_choice(choice: Any) -> Any:
    if isinstance(choice, str):
        return choice
    if isinstance(choice, dict):
        name = choice.get("name")
        if name is None and isinstance(choice.get("function"), dict):
            name = choice["function"].get("name")
        if isinstance(name, str) and name:
            return {"type": "function", "name": name}
    return choice


def _anthropic_tool_choice(choice: Any) -> Any:
    if isinstance(choice, str):
        return {
            "auto": {"type": "auto"},
            "required": {"type": "any"},
            "any": {"type": "any"},
            "none": {"type": "none"},
        }.get(choice, choice)
    if isinstance(choice, dict):
        name = choice.get("name")
        if name is None and isinstance(choice.get("function"), dict):
            name = choice["function"].get("name")
        if isinstance(name, str) and name:
            return {"type": "tool", "name": name}
    return choice


def _gemini_tool_config(choice: Any) -> Any:
    if isinstance(choice, str):
        mode = {"auto": "AUTO", "required": "ANY", "any": "ANY", "none": "NONE"}.get(choice)
        return {"functionCallingConfig": {"mode": mode}} if mode else None
    if isinstance(choice, dict):
        name = choice.get("name")
        if name is None and isinstance(choice.get("function"), dict):
            name = choice["function"].get("name")
        if isinstance(name, str) and name:
            return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
    return None


def _openai_chat_payload(model: str, request: Request, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    system = request.system
    if system:
        messages.append({"role": "system", "content": system})
    for message in request.messages:
        if message.role == "system":
            messages.append({"role": "system", "content": content_to_text(message.content)})
        elif message.role == "tool":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": message.tool_call_id or message.name or "",
                    "content": content_to_text(message.content),
                }
            )
        elif message.role == "assistant" and message.tool_calls:
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": content_to_text(message.content) or None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments or "{}"},
                    }
                    for call in message.tool_calls
                ],
            }
            messages.append(entry)
        else:
            entry = {"role": message.role, "content": message.content}
            if message.name and message.role in {"tool", "assistant", "user"}:
                entry["name"] = message.name
            messages.append(entry)

    payload: dict[str, Any] = {**request.extra, "model": model, "messages": messages}
    if request.max_tokens is not None:
        payload["max_tokens"] = request.max_tokens
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.reasoning_effort is not None:
        payload["reasoning_effort"] = request.reasoning_effort
    if request.tools:
        tools: list[dict[str, Any]] = []
        for tool in request.tools:
            if _is_web_search(tool):
                tools.append({"type": "web_search"})
            elif isinstance(tool, Tool):
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.parameters,
                        },
                    }
                )
            elif isinstance(tool, dict):
                if "function" in tool or tool.get("type") in {"web_search", "web_search_preview"}:
                    tools.append(tool)
                else:
                    parameters = (
                        tool.get("parameters")
                        or tool.get("input_schema")
                        or {
                            "type": "object",
                            "properties": {},
                        }
                    )
                    fn: dict[str, Any] = {"name": tool.get("name", ""), "parameters": parameters}
                    if tool.get("description"):
                        fn["description"] = tool["description"]
                    tools.append({"type": "function", "function": fn})
        payload["tools"] = tools
    if request.tool_choice is not None:
        payload["tool_choice"] = _chat_tool_choice(request.tool_choice)
    rf = _chat_response_format(request)
    if rf is not None:
        payload["response_format"] = rf
    payload["stream"] = stream
    return payload


def _chat_response_format(request: Request) -> dict[str, Any] | None:
    kind, schema = _structured_format(request)
    if kind is None:
        return None
    if kind == "json_schema":
        if schema is None:
            raise ValueError("json_schema structured output requires a schema")
        return {
            "type": "json_schema",
            "json_schema": {"name": _schema_name(request), "schema": schema},
        }
    if kind == "grammar":
        rf = request.response_format or {}
        return {"type": "grammar", "grammar": rf.get("grammar", rf)}
    return {"type": kind}


def _responses_payload(model: str, request: Request, stream: bool) -> dict[str, Any]:
    instructions = _system_text(request)
    items: list[dict[str, Any]] = []
    for message in _non_system_messages(request):
        if message.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id or message.name or "",
                    "output": content_to_text(message.content),
                }
            )
        elif message.role == "assistant":
            text = content_to_text(message.content)
            if text:
                items.append({"role": "assistant", "content": text})
            for call in message.tool_calls:
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.id,
                        "name": call.name,
                        "arguments": call.arguments or "{}",
                    }
                )
        else:
            item: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.name:
                item["name"] = message.name
            items.append(item)

    payload: dict[str, Any] = {**request.extra, "model": model, "input": items}
    if instructions:
        payload["instructions"] = instructions
    if request.max_tokens is not None:
        payload["max_output_tokens"] = request.max_tokens
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.reasoning_effort is not None:
        payload["reasoning"] = {"effort": request.reasoning_effort}
    if request.tools:
        tools: list[dict[str, Any]] = []
        for tool in request.tools:
            if _is_web_search(tool):
                tools.append({"type": "web_search"})
            elif isinstance(tool, Tool):
                tools.append(
                    {
                        "type": "function",
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    }
                )
            elif isinstance(tool, dict):
                if tool.get("type") in {"web_search", "web_search_preview"} or "function" in tool:
                    tools.append(tool)
                else:
                    entry: dict[str, Any] = {
                        "type": "function",
                        "name": tool.get("name", ""),
                        "parameters": tool.get("parameters")
                        or tool.get("input_schema")
                        or {"type": "object", "properties": {}},
                    }
                    if tool.get("description"):
                        entry["description"] = tool["description"]
                    tools.append(entry)
        payload["tools"] = tools
    if request.tool_choice is not None:
        payload["tool_choice"] = _responses_tool_choice(request.tool_choice)
    kind, schema = _structured_format(request)
    if kind == "json_object":
        payload["text"] = {"format": {"type": "json_object"}}
    elif kind == "json_schema":
        if schema is None:
            raise ValueError("json_schema structured output requires a schema")
        payload["text"] = {
            "format": {"type": "json_schema", "name": _schema_name(request), "schema": schema}
        }
    elif kind == "grammar":
        rf = request.response_format or {}
        payload["text"] = {"format": {"type": "grammar", "grammar": rf.get("grammar", rf)}}
    payload["stream"] = stream
    return payload


def _anthropic_payload(model: str, request: Request, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    for message in _non_system_messages(request):
        if message.role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id or message.name or "",
                "content": content_to_text(message.content),
            }
            if (
                messages
                and messages[-1]["role"] == "user"
                and isinstance(messages[-1]["content"], list)
            ):
                messages[-1]["content"].append(block)
            else:
                messages.append({"role": "user", "content": [block]})
        elif message.role == "assistant":
            if message.tool_calls:
                blocks: list[dict[str, Any]] = []
                text = content_to_text(message.content)
                if text:
                    blocks.append({"type": "text", "text": text})
                for call in message.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": _parse_arguments(call.arguments),
                        }
                    )
                messages.append({"role": "assistant", "content": blocks})
            else:
                messages.append({"role": "assistant", "content": content_to_text(message.content)})
        elif message.role == "user":
            messages.append({"role": "user", "content": message.content})
        else:
            raise ValueError(f"unsupported Anthropic message role: {message.role}")

    payload: dict[str, Any] = {**request.extra, "model": model, "messages": messages}
    system = _system_text(request)
    if system:
        payload["system"] = system
    payload["max_tokens"] = request.max_tokens or DEFAULT_ANTHROPIC_MAX_TOKENS
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.tools:
        tools: list[dict[str, Any]] = []
        for tool in request.tools:
            if _is_web_search(tool):
                tools.append({"type": "web_search"})
            elif isinstance(tool, Tool):
                tools.append(
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.parameters,
                    }
                )
            elif isinstance(tool, dict):
                if "input_schema" in tool or (tool.get("type") == "custom" and "name" in tool):
                    entry = {
                        "name": tool.get("name", ""),
                        "input_schema": tool.get("input_schema")
                        or tool.get("parameters")
                        or {"type": "object", "properties": {}},
                    }
                    if tool.get("description"):
                        entry["description"] = tool["description"]
                    tools.append(entry)
                elif tool.get("type") in {"web_search", "web_search_20250305"}:
                    tools.append(tool)
                else:
                    entry = {
                        "name": tool.get("name", ""),
                        "input_schema": tool.get("parameters")
                        or tool.get("input_schema")
                        or {
                            "type": "object",
                            "properties": {},
                        },
                    }
                    if tool.get("description"):
                        entry["description"] = tool["description"]
                    tools.append(entry)
        payload["tools"] = tools
    if request.tool_choice is not None:
        payload["tool_choice"] = _anthropic_tool_choice(request.tool_choice)
    kind, schema = _structured_format(request)
    output_config: dict[str, Any] = dict(payload.get("output_config") or {})
    if kind == "json_object":
        output_config["format"] = {"type": "json_object"}
    elif kind == "json_schema":
        if schema is None:
            raise ValueError("json_schema structured output requires a schema")
        output_config["format"] = {
            "type": "json_schema",
            "schema": schema,
            "name": _schema_name(request),
        }
    elif kind == "grammar":
        rf = request.response_format or {}
        output_config["format"] = {"type": "grammar", "grammar": rf.get("grammar", rf)}
    if request.reasoning_effort is not None:
        output_config["effort"] = request.reasoning_effort
    if output_config:
        payload["output_config"] = output_config
    payload["stream"] = stream
    return payload


def _gemini_payload(model: str, request: Request, stream: bool) -> dict[str, Any]:
    contents: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for message in _non_system_messages(request):
        if message.role == "tool":
            name = message.name
            if not name and message.tool_call_id:
                name = call_names.get(message.tool_call_id)
            response_value = _parse_arguments(content_to_text(message.content))
            if not response_value and content_to_text(message.content):
                response_value = {"content": content_to_text(message.content)}
            part = {
                "functionResponse": {
                    "name": name or message.tool_call_id or "tool",
                    "response": response_value,
                }
            }
            contents.append({"role": "user", "parts": [part]})
        elif message.role == "assistant":
            parts: list[dict[str, Any]] = []
            text = content_to_text(message.content)
            if text:
                parts.append({"text": text})
            for call in message.tool_calls:
                call_names[call.id] = call.name
                parts.append(
                    {
                        "functionCall": {
                            "name": call.name,
                            "args": _parse_arguments(call.arguments),
                        }
                    }
                )
            if not parts:
                parts.append({"text": ""})
            contents.append({"role": "model", "parts": parts})
        elif message.role == "user":
            content = message.content
            if isinstance(content, str):
                parts = [{"text": content}]
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        parts.append({"text": part.get("text", "")})
                    elif isinstance(part, str):
                        parts.append({"text": part})
                if not parts:
                    parts = [{"text": content_to_text(content)}]
            else:
                parts = [{"text": content_to_text(content)}]
            contents.append({"role": "user", "parts": parts})
        else:
            raise ValueError(f"unsupported Gemini message role: {message.role}")

    payload: dict[str, Any] = {**request.extra, "contents": contents}
    system = _system_text(request)
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    generation_config: dict[str, Any] = dict(payload.get("generationConfig") or {})
    if request.max_tokens is not None:
        generation_config["maxOutputTokens"] = request.max_tokens
    if request.temperature is not None:
        generation_config["temperature"] = request.temperature
    if request.top_p is not None:
        generation_config["topP"] = request.top_p
    kind, schema = _structured_format(request)
    if kind == "json_schema":
        if schema is None:
            raise ValueError("json_schema structured output requires a schema")
        generation_config["responseMimeType"] = "application/json"
        generation_config["responseSchema"] = schema
    elif kind == "json_object":
        generation_config["responseMimeType"] = "application/json"
    if request.reasoning_effort is not None:
        generation_config["thinkingConfig"] = {"thinkingLevel": request.reasoning_effort}
    if generation_config:
        payload["generationConfig"] = generation_config
    if request.tools:
        declarations: list[dict[str, Any]] = []
        has_google_search = False
        for tool in request.tools:
            if _is_web_search(tool):
                has_google_search = True
            elif isinstance(tool, Tool):
                declarations.append(
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    }
                )
            elif isinstance(tool, dict):
                if "functionDeclarations" in tool:
                    declarations.extend(tool["functionDeclarations"])
                elif tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                    fn = tool["function"]
                    declarations.append(
                        {
                            "name": fn.get("name", ""),
                            "description": fn.get("description", ""),
                            "parameters": fn.get("parameters")
                            or {"type": "object", "properties": {}},
                        }
                    )
                else:
                    declarations.append(
                        {
                            "name": tool.get("name", ""),
                            "description": tool.get("description", ""),
                            "parameters": tool.get("parameters")
                            or tool.get("input_schema")
                            or {"type": "object", "properties": {}},
                        }
                    )
        tools_payload: list[dict[str, Any]] = []
        if declarations:
            tools_payload.append({"functionDeclarations": declarations})
        if has_google_search:
            tools_payload.append({"googleSearch": {}})
        if tools_payload:
            payload["tools"] = tools_payload
    if request.tool_choice is not None:
        config = _gemini_tool_config(request.tool_choice)
        if config:
            payload["toolConfig"] = config
    return payload


def build_payload(
    dialect: str, model: str, request: Request, *, stream: bool = False
) -> dict[str, Any]:
    if dialect == "openai":
        return _openai_chat_payload(model, request, stream)
    if dialect == "responses":
        return _responses_payload(model, request, stream)
    if dialect == "anthropic":
        return _anthropic_payload(model, request, stream)
    if dialect == "gemini":
        return _gemini_payload(model, request, stream)
    raise ValueError(f"unsupported dialect: {dialect}")


# ── Response parsing ────────────────────────────────────────────────────────


def _usage_from_any(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    if "prompt_tokens" in raw or "completion_tokens" in raw:
        input_tokens = int(raw.get("prompt_tokens") or 0)
        output_tokens = int(raw.get("completion_tokens") or 0)
        total = int(raw.get("total_tokens") or input_tokens + output_tokens)
        return Usage(input_tokens, output_tokens, total)
    if "input_tokens" in raw or "output_tokens" in raw:
        input_tokens = int(raw.get("input_tokens") or 0)
        output_tokens = int(raw.get("output_tokens") or 0)
        total = int(raw.get("total_tokens") or input_tokens + output_tokens)
        return Usage(input_tokens, output_tokens, total)
    if "promptTokenCount" in raw or "candidatesTokenCount" in raw:
        input_tokens = int(raw.get("promptTokenCount") or 0)
        output_tokens = int(raw.get("candidatesTokenCount") or 0)
        total = int(raw.get("totalTokenCount") or input_tokens + output_tokens)
        return Usage(input_tokens, output_tokens, total)
    return Usage()


def _parse_openai_chat(data: dict[str, Any], model: str) -> Completion:
    raw_choices = data.get("choices")
    choices: list[Any] = raw_choices if isinstance(raw_choices, list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    _raw_message = choice.get("message")
    message: dict[str, Any] = _raw_message if isinstance(_raw_message, dict) else {}
    raw_content = message.get("content")
    text = content_to_text(raw_content)
    calls: list[ToolCall] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        _raw_fn = call.get("function")
        fn: dict[str, Any] = _raw_fn if isinstance(_raw_fn, dict) else {}
        calls.append(
            ToolCall(
                id=str(call.get("id") or ""),
                name=str(fn.get("name") or call.get("name") or ""),
                arguments=_args_string(fn.get("arguments", call.get("arguments"))),
            )
        )
    return Completion(
        text=text,
        tool_calls=calls,
        finish_reason=choice.get("finish_reason"),
        usage=_usage_from_any(data.get("usage")),
        model=data.get("model") or model,
        response_id=data.get("id"),
        dialect="openai",
        raw=data,
    )


def _parse_responses(data: dict[str, Any], model: str) -> Completion:
    texts: list[str] = []
    calls: list[ToolCall] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in {
                    "output_text",
                    "text",
                    "refusal",
                }:
                    value = part.get("text", part.get("refusal"))
                    if isinstance(value, str):
                        texts.append(value)
        elif item_type == "function_call":
            calls.append(
                ToolCall(
                    id=str(item.get("call_id") or item.get("id") or ""),
                    name=str(item.get("name") or ""),
                    arguments=_args_string(item.get("arguments")),
                )
            )
    finish_reason = "stop"
    status = data.get("status")
    if status == "incomplete":
        reason = (data.get("incomplete_details") or {}).get("reason")
        finish_reason = "length" if reason == "max_output_tokens" else reason or "stop"
    elif status == "failed":
        error = data.get("error")
        if isinstance(error, dict):
            raise error_from_payload({"error": error}, dialect="responses")
        finish_reason = "error"
    if calls and finish_reason == "stop":
        finish_reason = "tool_calls"
    return Completion(
        text="".join(texts),
        tool_calls=calls,
        finish_reason=finish_reason,
        usage=_usage_from_any(data.get("usage")),
        model=data.get("model") or model,
        response_id=data.get("id"),
        dialect="responses",
        raw=data,
    )


def _parse_anthropic(data: dict[str, Any], model: str) -> Completion:
    texts: list[str] = []
    calls: list[ToolCall] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            calls.append(
                ToolCall(
                    id=str(block.get("id") or ""),
                    name=str(block.get("name") or ""),
                    arguments=_args_string(block.get("input", {})),
                )
            )
    stop_reason = data.get("stop_reason")
    finish_reason = {
        "end_turn": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
        "stop_sequence": "stop",
        "pause_turn": "stop",
        "refusal": "content_filter",
    }.get(str(stop_reason), stop_reason)
    return Completion(
        text="".join(texts),
        tool_calls=calls,
        finish_reason=finish_reason,
        usage=_usage_from_any(data.get("usage")),
        model=data.get("model") or model,
        response_id=data.get("id"),
        dialect="anthropic",
        raw=data,
    )


def _parse_gemini(data: dict[str, Any], model: str) -> Completion:
    raw_candidates = data.get("candidates")
    candidates: list[Any] = raw_candidates if isinstance(raw_candidates, list) else []
    candidate = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    _raw_content = candidate.get("content")
    content: dict[str, Any] = _raw_content if isinstance(_raw_content, dict) else {}
    texts: list[str] = []
    calls: list[ToolCall] = []
    for index, part in enumerate(content.get("parts") or []):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str) and not part.get("thought"):
            texts.append(part["text"])
        func = part.get("functionCall")
        if isinstance(func, dict):
            calls.append(
                ToolCall(
                    id=str(func.get("id") or f"call_{index}"),
                    name=str(func.get("name") or ""),
                    arguments=_args_string(func.get("args", {})),
                )
            )
    finish = candidate.get("finishReason")
    finish_reason = {
        "STOP": "tool_calls" if calls else "stop",
        "MAX_TOKENS": "length",
        "SAFETY": "content_filter",
        "RECITATION": "content_filter",
    }.get(str(finish), finish)
    return Completion(
        text="".join(texts),
        tool_calls=calls,
        finish_reason=finish_reason,
        usage=_usage_from_any(data.get("usageMetadata")),
        model=data.get("modelVersion") or model,
        response_id=data.get("responseId"),
        dialect="gemini",
        raw=data,
    )


def parse_completion(
    dialect: str,
    model: str,
    data: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> Completion:
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        raise error_from_payload(data, dialect=dialect)
    if dialect == "openai":
        completion = _parse_openai_chat(data, model)
    elif dialect == "responses":
        completion = _parse_responses(data, model)
    elif dialect == "anthropic":
        completion = _parse_anthropic(data, model)
    elif dialect == "gemini":
        completion = _parse_gemini(data, model)
    else:
        raise ValueError(f"unsupported dialect: {dialect}")
    completion.headers = dict(headers or {})
    completion.gateway = GatewayMetadata.from_headers(headers)
    return completion


# ── SSE parsing ─────────────────────────────────────────────────────────────


def iter_sse(lines: Iterable[str | bytes]) -> Iterator[tuple[str, str]]:
    event_name = ""
    data_lines: list[str] = []
    for raw_line in lines:
        line = (
            raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
        )
        line = line.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event_name, "\n".join(data_lines)
            event_name = ""
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            value = line[len("data:") :]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)
    if data_lines:
        yield event_name, "\n".join(data_lines)


def _maybe_json(data: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_stream_events(
    dialect: str,
    sse: Iterable[tuple[str, str]],
    *,
    gateway: GatewayMetadata | None = None,
) -> Iterator[StreamEvent]:
    if dialect == "openai":
        yield from _parse_openai_stream(sse, gateway)
    elif dialect == "responses":
        yield from _parse_responses_stream(sse, gateway)
    elif dialect == "anthropic":
        yield from _parse_anthropic_stream(sse, gateway)
    elif dialect == "gemini":
        yield from _parse_gemini_stream(sse, gateway)
    else:
        raise ValueError(f"unsupported dialect: {dialect}")


def _done_event(
    *,
    finish_reason: str | None = None,
    usage: Usage | None = None,
    gateway: GatewayMetadata | None = None,
    raw: dict[str, Any] | None = None,
) -> StreamEvent:
    return StreamEvent(
        type="done",
        finish_reason=finish_reason,
        usage=usage,
        gateway=gateway,
        raw=raw,
    )


def _parse_openai_stream(
    sse: Iterable[tuple[str, str]], gateway: GatewayMetadata | None
) -> Iterator[StreamEvent]:
    finish_reason: str | None = None
    usage: Usage | None = None
    saw_done = False
    for _, data in sse:
        if data.strip() == "[DONE]":
            saw_done = True
            break
        payload = _maybe_json(data)
        if payload is None:
            continue
        if isinstance(payload.get("error"), dict):
            raise parse_gateway_error(502, payload, {}, dialect="openai")
        if payload.get("usage"):
            usage = _usage_from_any(payload.get("usage"))
            yield StreamEvent(type="usage", usage=usage, gateway=gateway, raw=payload)
        choices = payload.get("choices") if isinstance(payload.get("choices"), list) else []
        if choices and isinstance(choices[0], dict):
            choice = choices[0]
            _raw_delta = choice.get("delta")
            delta: dict[str, Any] = _raw_delta if isinstance(_raw_delta, dict) else {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                yield StreamEvent(
                    type="text_delta", text=delta["content"], gateway=gateway, raw=payload
                )
            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                yield StreamEvent(
                    type="thinking_delta",
                    text=delta["reasoning_content"],
                    gateway=gateway,
                    raw=payload,
                )
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                _raw_fn = call.get("function")
                fn: dict[str, Any] = _raw_fn if isinstance(_raw_fn, dict) else {}
                call_obj = ToolCall(
                    id=str(call.get("id") or ""),
                    name=str(fn.get("name") or ""),
                    arguments="",
                )
                yield StreamEvent(
                    type="tool_call_delta",
                    tool_call=call_obj,
                    tool_index=int(call.get("index", 0)),
                    arguments_delta=fn.get("arguments")
                    if isinstance(fn.get("arguments"), str)
                    else None,
                    gateway=gateway,
                    raw=payload,
                )
            if choice.get("finish_reason") is not None:
                finish_reason = choice.get("finish_reason")
    if not saw_done:
        # A truncated upstream stream still ends with a done event so
        # callers can inspect finish_reason/usage.
        pass
    yield _done_event(finish_reason=finish_reason, usage=usage, gateway=gateway)


def _parse_responses_stream(
    sse: Iterable[tuple[str, str]], gateway: GatewayMetadata | None
) -> Iterator[StreamEvent]:
    usage: Usage | None = None
    finish_reason: str | None = None
    final_response: dict[str, Any] | None = None
    for event_name, data in sse:
        payload = _maybe_json(data)
        if payload is None:
            continue
        event_type = str(payload.get("type") or event_name)
        if event_type == "error" or (event_name == "error"):
            raise error_from_payload(payload, dialect="responses")
        if event_type == "response.output_text.delta":
            delta = payload.get("delta")
            if isinstance(delta, str) and delta:
                yield StreamEvent(type="text_delta", text=delta, gateway=gateway, raw=payload)
        elif event_type == "response.function_call_arguments.delta":
            delta = payload.get("delta")
            _raw_item = payload.get("item")
            item: dict[str, Any] = _raw_item if isinstance(_raw_item, dict) else {}
            yield StreamEvent(
                type="tool_call_delta",
                tool_call=ToolCall(
                    id=str(item.get("call_id") or item.get("id") or payload.get("item_id") or ""),
                    name=str(item.get("name") or ""),
                    arguments="",
                ),
                tool_index=payload.get("output_index"),
                arguments_delta=delta if isinstance(delta, str) else None,
                gateway=gateway,
                raw=payload,
            )
        elif event_type == "response.output_item.added":
            _raw_item = payload.get("item")
            item = _raw_item if isinstance(_raw_item, dict) else {}
            if item.get("type") == "function_call":
                yield StreamEvent(
                    type="tool_call_delta",
                    tool_call=ToolCall(
                        id=str(item.get("call_id") or item.get("id") or ""),
                        name=str(item.get("name") or ""),
                        arguments="",
                    ),
                    tool_index=payload.get("output_index"),
                    arguments_delta="",
                    gateway=gateway,
                    raw=payload,
                )
        elif event_type in {"response.completed", "response.incomplete", "response.failed"}:
            _raw_response = payload.get("response")
            response: dict[str, Any] = _raw_response if isinstance(_raw_response, dict) else {}
            final_response = response
            usage = _usage_from_any(response.get("usage"))
            if event_type == "response.failed":
                error = response.get("error")
                if isinstance(error, dict):
                    raise error_from_payload({"error": error}, dialect="responses")
            if event_type == "response.incomplete":
                reason = (response.get("incomplete_details") or {}).get("reason")
                finish_reason = "length" if reason == "max_output_tokens" else reason or "stop"
            else:
                finish_reason = "stop"
            if usage.total_tokens or usage.input_tokens or usage.output_tokens:
                yield StreamEvent(type="usage", usage=usage, gateway=gateway, raw=payload)
    yield _done_event(finish_reason=finish_reason, usage=usage, gateway=gateway, raw=final_response)


def _parse_anthropic_stream(
    sse: Iterable[tuple[str, str]], gateway: GatewayMetadata | None
) -> Iterator[StreamEvent]:
    input_tokens = 0
    output_tokens = 0
    finish_reason: str | None = None
    for event_name, data in sse:
        payload = _maybe_json(data)
        if payload is None:
            continue
        event_type = str(payload.get("type") or event_name)
        if event_type == "error" or event_name == "error":
            raise error_from_payload(payload, dialect="anthropic")
        if event_type == "message_start":
            _raw_message = payload.get("message")
            message: dict[str, Any] = _raw_message if isinstance(_raw_message, dict) else {}
            usage = _usage_from_any(message.get("usage"))
            input_tokens = usage.input_tokens
            if usage.total_tokens or usage.input_tokens or usage.output_tokens:
                yield StreamEvent(type="usage", usage=usage, gateway=gateway, raw=payload)
        elif event_type == "content_block_start":
            _raw_block = payload.get("content_block")
            block: dict[str, Any] = _raw_block if isinstance(_raw_block, dict) else {}
            if block.get("type") == "tool_use":
                yield StreamEvent(
                    type="tool_call_delta",
                    tool_call=ToolCall(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        arguments="",
                    ),
                    tool_index=payload.get("index"),
                    arguments_delta="",
                    gateway=gateway,
                    raw=payload,
                )
        elif event_type == "content_block_delta":
            _raw_delta = payload.get("delta")
            delta: dict[str, Any] = _raw_delta if isinstance(_raw_delta, dict) else {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                yield StreamEvent(
                    type="text_delta", text=delta["text"], gateway=gateway, raw=payload
                )
            elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                yield StreamEvent(
                    type="thinking_delta",
                    text=delta["thinking"],
                    gateway=gateway,
                    raw=payload,
                )
            elif delta.get("type") == "input_json_delta" and isinstance(
                delta.get("partial_json"), str
            ):
                yield StreamEvent(
                    type="tool_call_delta",
                    tool_index=payload.get("index"),
                    arguments_delta=delta["partial_json"],
                    gateway=gateway,
                    raw=payload,
                )
        elif event_type == "message_delta":
            _raw_delta = payload.get("delta")
            delta = _raw_delta if isinstance(_raw_delta, dict) else {}
            stop_reason = delta.get("stop_reason")
            if stop_reason:
                finish_reason = {
                    "end_turn": "stop",
                    "max_tokens": "length",
                    "tool_use": "tool_calls",
                    "stop_sequence": "stop",
                }.get(str(stop_reason), stop_reason)
            _raw_usage_raw = payload.get("usage")
            usage_raw: dict[str, Any] = _raw_usage_raw if isinstance(_raw_usage_raw, dict) else {}
            if "output_tokens" in usage_raw:
                output_tokens = int(usage_raw.get("output_tokens") or 0)
            if usage_raw:
                usage = Usage(
                    input_tokens,
                    output_tokens,
                    input_tokens + output_tokens,
                )
                yield StreamEvent(type="usage", usage=usage, gateway=gateway, raw=payload)
        elif event_type == "message_stop":
            usage = None
            if input_tokens or output_tokens:
                usage = Usage(input_tokens, output_tokens, input_tokens + output_tokens)
            yield _done_event(finish_reason=finish_reason, usage=usage, gateway=gateway)
            return
    usage = (
        Usage(input_tokens, output_tokens, input_tokens + output_tokens)
        if (input_tokens or output_tokens)
        else None
    )
    yield _done_event(finish_reason=finish_reason, usage=usage, gateway=gateway)


def _parse_gemini_stream(
    sse: Iterable[tuple[str, str]], gateway: GatewayMetadata | None
) -> Iterator[StreamEvent]:
    finish_reason: str | None = None
    usage: Usage | None = None
    for _, data in sse:
        payload = _maybe_json(data)
        if payload is None:
            continue
        if isinstance(payload.get("error"), dict):
            raise parse_gateway_error(502, payload, {}, dialect="gemini")
        candidates = (
            payload.get("candidates") if isinstance(payload.get("candidates"), list) else []
        )
        candidate = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
        _raw_content = candidate.get("content")
        content: dict[str, Any] = _raw_content if isinstance(_raw_content, dict) else {}
        for index, part in enumerate(content.get("parts") or []):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str) and not part.get("thought"):
                yield StreamEvent(
                    type="text_delta", text=part["text"], gateway=gateway, raw=payload
                )
            func = part.get("functionCall")
            if isinstance(func, dict):
                yield StreamEvent(
                    type="tool_call_delta",
                    tool_index=index,
                    tool_call=ToolCall(
                        id=str(func.get("id") or f"call_{index}"),
                        name=str(func.get("name") or ""),
                        arguments="",
                    ),
                    arguments_delta=_args_string(func.get("args", {})),
                    gateway=gateway,
                    raw=payload,
                )
        if candidate.get("finishReason"):
            finish = candidate["finishReason"]
            finish_reason = {
                "STOP": "stop",
                "MAX_TOKENS": "length",
                "SAFETY": "content_filter",
            }.get(str(finish), finish)
        if payload.get("usageMetadata"):
            usage = _usage_from_any(payload.get("usageMetadata"))
            yield StreamEvent(type="usage", usage=usage, gateway=gateway, raw=payload)
    yield _done_event(finish_reason=finish_reason, usage=usage, gateway=gateway)
