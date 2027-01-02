"""Google Gemini GenerateContent dialect adapter (issue #130)."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import parse_qsl, unquote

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
from opengateway.errors import (
    GatewayError,
    gemini_error_body,
    stream_error_frame,
)

GEMINI_METHODS = {"generateContent", "streamGenerateContent", "countTokens"}
_PERCENT_SLASH_RE = re.compile(r"%2[fF]")


def parse_gemini_path(raw_path: str) -> tuple[str, str]:
    """Parse ``/v1/models/{model}:{method}`` preserving raw encoding.

    Returns ``(model, method)``. Literal ``/`` and a single-encoded
    ``%2F`` are both supported; double/mixed encoding and dot segments
    are rejected.
    """
    prefix = "/v1/models/"
    if not raw_path.startswith(prefix):
        raise GatewayError("Not Found", code="not_found")
    remainder = raw_path[len(prefix) :]
    if ":" not in remainder:
        raise GatewayError("Not Found", code="not_found")
    raw_model, _, method = remainder.rpartition(":")
    if method not in GEMINI_METHODS:
        raise GatewayError(f"unsupported model method: {method}", code="not_found")
    model = validate_gemini_model_path(raw_model)
    return model, method


def validate_gemini_model_path(raw_model: str) -> str:
    if not raw_model:
        raise error_param("missing model in path", "model")
    if "%" in raw_model and re.search(r"%25", raw_model, re.IGNORECASE):
        raise error_param("double-encoded model path is not allowed", "model")
    has_encoded_slash = bool(_PERCENT_SLASH_RE.search(raw_model))
    has_literal_slash = "/" in raw_model
    if has_encoded_slash and has_literal_slash:
        raise error_param(
            "mixed encoded and literal slashes in model path are not allowed", "model"
        )
    try:
        decoded = unquote(raw_model, errors="strict")
    except UnicodeDecodeError as exc:
        raise error_param("invalid model path encoding", "model") from exc
    if "\x00" in decoded or "\\" in decoded:
        raise error_param("invalid model path", "model")
    if decoded.startswith("/") or decoded.endswith("/") or "//" in decoded:
        raise error_param("invalid model path", "model")
    for segment in decoded.split("/"):
        if segment in {"", ".", ".."}:
            raise error_param("dot or empty segments are not allowed in model path", "model")
    if any(part == "%" for part in decoded.split("/")):
        raise error_param("invalid model path encoding", "model")
    return decoded


def validate_gemini_query(method: str, query: str) -> None:
    pairs = parse_qsl(query, keep_blank_values=True)
    if method == "streamGenerateContent":
        for name, value in pairs:
            if name != "alt":
                raise error_param(f"unsupported query parameter: {name}", name)
            if value not in {"sse", ""}:
                raise error_param(f"unsupported value for alt: {value}", "alt")
        return
    if pairs:
        name = pairs[0][0]
        raise error_param(f"unsupported query parameter: {name}", name)


# ── Request parsing ─────────────────────────────────────────────────────────

_ALLOWED_TOP_LEVEL = {
    "contents",
    "systemInstruction",
    "generationConfig",
    "safetySettings",
    "tools",
    "toolConfig",
    "cachedContent",
}


def parse_gemini_request(
    payload: dict[str, Any],
    *,
    model: str,
    method: str,
) -> DialectRequest:
    unknown = sorted(set(payload) - _ALLOWED_TOP_LEVEL)
    if unknown:
        raise error_param(f"unsupported field: {unknown[0]}", unknown[0])
    if "contents" not in payload:
        raise error_param("missing or empty field: contents", "contents")
    messages = _parse_contents(payload.get("contents"))
    system_text = _parse_system_instruction(payload.get("systemInstruction"))
    if system_text:
        messages.insert(0, {"role": "system", "content": system_text})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": method == "streamGenerateContent",
    }
    field_map: dict[str, str] = {
        "messages": "contents",
        "tools": "tools",
        "tool_choice": "toolConfig",
        "response_format": "generationConfig.responseSchema",
        "reasoning_effort": "generationConfig.thinkingConfig",
        "max_tokens": "generationConfig.maxOutputTokens",
    }

    if payload.get("systemInstruction") is not None:
        field_map["system"] = "systemInstruction"
    if payload.get("tools") is not None:
        body["tools"] = _parse_tools(payload["tools"])
    if payload.get("toolConfig") is not None:
        body["tool_choice"] = _parse_tool_config(payload["toolConfig"])

    config = payload.get("generationConfig")
    if config is not None:
        if not isinstance(config, dict):
            raise error_param("generationConfig must be an object", "generationConfig")
        _apply_generation_config(config, body, field_map)

    if payload.get("safetySettings") is not None:
        _validate_safety_settings(payload["safetySettings"])

    metadata = {
        "method": method,
        "safetySettings": payload.get("safetySettings"),
        "generationConfig": config,
        "tools": payload.get("tools"),
        "toolConfig": payload.get("toolConfig"),
    }
    return DialectRequest(
        dialect="gemini",
        model=model,
        chat_body=body,
        stream=method == "streamGenerateContent",
        field_map=field_map,
        metadata=metadata,
        trace_body=payload,
        response_dialect="gemini",
        count_tokens=method == "countTokens",
    )


def _parse_system_instruction(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, dict):
        raise error_param("systemInstruction must be an object", "systemInstruction")
    unknown = sorted(set(raw) - {"parts", "role"})
    if unknown:
        raise error_param(f"unsupported field: systemInstruction.{unknown[0]}", "systemInstruction")
    parts = raw.get("parts")
    if not isinstance(parts, list):
        raise error_param("systemInstruction.parts must be an array", "systemInstruction")
    pieces: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            raise error_param("systemInstruction parts must be text parts", "systemInstruction")
        pieces.append(part["text"])
    return "\n".join(pieces)


def _parse_contents(raw_contents: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_contents, list) or not raw_contents:
        raise error_param("missing or empty field: contents", "contents")
    messages: list[dict[str, Any]] = []
    call_ids: dict[str, str] = {}
    for item in raw_contents:
        if not isinstance(item, dict):
            raise error_param("contents entries must be objects", "contents")
        unknown = sorted(set(item) - {"role", "parts"})
        if unknown:
            raise error_param(f"unsupported field: contents.{unknown[0]}", "contents")
        role = item.get("role", "user")
        if role == "model":
            canonical_role = "assistant"
        elif role == "user":
            canonical_role = "user"
        else:
            raise error_param(f"unsupported role in contents: {role}", "contents")
        parts = item.get("parts")
        if not isinstance(parts, list) or not parts:
            raise error_param("content parts must be a non-empty array", "contents")
        text_parts: list[str] = []
        rich_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_messages: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                raise error_param("parts entries must be objects", "contents")
            known_keys = {
                key
                for key in ("text", "inlineData", "fileData", "functionCall", "functionResponse")
                if key in part
            }
            extra_keys = set(part) - known_keys - {"thought", "thoughtSignature"}
            if extra_keys:
                raise error_param(f"unsupported field in part: {sorted(extra_keys)[0]}", "contents")
            if len(known_keys) != 1:
                raise error_param("each part must contain exactly one payload", "contents")
            if "text" in part:
                text = part.get("text")
                if not isinstance(text, str):
                    raise error_param("text part must be a string", "contents")
                if part.get("thought") is True:
                    continue
                text_parts.append(text)
                rich_parts.append({"type": "text", "text": text})
            elif "inlineData" in part:
                inline = part.get("inlineData")
                if not isinstance(inline, dict):
                    raise error_param("inlineData must be an object", "contents")
                mime = inline.get("mimeType")
                data = inline.get("data")
                if not isinstance(mime, str) or not isinstance(data, str):
                    raise error_param("inlineData needs mimeType and data", "contents")
                if mime.startswith("image/"):
                    rich_parts.append(
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                    )
                else:
                    rich_parts.append({"type": "file", "file": {"file_id": f"inline:{mime}"}})
            elif "fileData" in part:
                file_data = part.get("fileData")
                if not isinstance(file_data, dict):
                    raise error_param("fileData must be an object", "contents")
                mime = file_data.get("mimeType")
                uri = file_data.get("fileUri")
                if not isinstance(uri, str) or not uri:
                    raise error_param("fileData needs fileUri", "contents")
                if isinstance(mime, str) and mime.startswith("image/"):
                    rich_parts.append({"type": "image_url", "image_url": {"url": uri}})
                else:
                    rich_parts.append({"type": "file", "file": {"file_id": uri}})
            elif "functionCall" in part:
                call = part.get("functionCall")
                if not isinstance(call, dict):
                    raise error_param("functionCall must be an object", "contents")
                name = call.get("name")
                args = call.get("args", {})
                if not isinstance(name, str) or not name:
                    raise error_param("functionCall needs name", "contents")
                call_id = f"call_{uuid.uuid4().hex[:12]}"
                call_ids[name] = call_id
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args if args is not None else {}, default=str),
                        },
                    }
                )
            elif "functionResponse" in part:
                response = part.get("functionResponse")
                if not isinstance(response, dict):
                    raise error_param("functionResponse must be an object", "contents")
                name = response.get("name")
                if not isinstance(name, str) or not name:
                    raise error_param("functionResponse needs name", "contents")
                payload_value = response.get("response", {})
                tool_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_ids.get(name, name),
                        "content": json.dumps(payload_value, default=str),
                    }
                )

        for tool_message in tool_messages:
            messages.append(tool_message)
        if tool_calls:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts) if text_parts else None,
                "tool_calls": tool_calls,
            }
            messages.append(message)
        elif rich_parts:
            if all(part.get("type") == "text" for part in rich_parts):
                messages.append({"role": canonical_role, "content": "\n".join(text_parts)})
            else:
                messages.append({"role": canonical_role, "content": rich_parts})
        elif text_parts:
            messages.append({"role": canonical_role, "content": "\n".join(text_parts)})
    if not messages:
        raise error_param("missing or empty field: contents", "contents")
    return messages


def _parse_tools(raw_tools: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tools, list):
        raise error_param("tools must be an array", "tools")
    tools: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict) or not tool:
            raise error_param("tools entries must be non-empty objects", "tools")
        unknown = set(tool) - {
            "functionDeclarations",
            "googleSearch",
            "google_search",
            "codeExecution",
            "code_execution",
            "urlContext",
            "url_context",
        }
        if unknown:
            raise error_param(f"unsupported field in tools: {sorted(unknown)[0]}", "tools")
        if "functionDeclarations" in tool:
            declarations = tool["functionDeclarations"]
            if not isinstance(declarations, list) or not declarations:
                raise error_param("functionDeclarations must be a non-empty array", "tools")
            for decl in declarations:
                if not isinstance(decl, dict):
                    raise error_param("function declarations must be objects", "tools")
                name = decl.get("name")
                if not isinstance(name, str) or not name:
                    raise error_param("function declaration needs a name", "tools")
                # google-genai sends the JSON Schema field in snake_case, and its
                # ``parameters`` form spells types in upper case ("OBJECT").
                parameters = decl.get("parametersJsonSchema", decl.get("parameters_json_schema"))
                if parameters is None:
                    parameters = _normalize_schema(decl.get("parameters"))
                if parameters is None:
                    parameters = {"type": "object", "properties": {}}
                if not isinstance(parameters, dict):
                    raise error_param("function declaration parameters must be an object", "tools")
                function: dict[str, Any] = {"name": name, "parameters": parameters}
                if isinstance(decl.get("description"), str):
                    function["description"] = decl["description"]
                tools.append({"type": "function", "function": function})
        if any(key in tool for key in ("googleSearch", "google_search")):
            tools.append({"type": "web_search"})
        # Documented built-in tools (codeExecution, urlContext) are validated
        # and accepted; they execute provider-side where the upstream supports
        # them and are not translated into OpenAI function schemas.
    return tools


def _parse_tool_config(raw: Any) -> Any:
    if not isinstance(raw, dict):
        raise error_param("toolConfig must be an object", "toolConfig")
    unknown = set(raw) - {"functionCallingConfig"}
    if unknown:
        raise error_param(f"unsupported field: toolConfig.{sorted(unknown)[0]}", "toolConfig")
    config = raw.get("functionCallingConfig")
    if config is None:
        return "auto"
    if not isinstance(config, dict):
        raise error_param("functionCallingConfig must be an object", "toolConfig")
    unknown = set(config) - {"mode", "allowedFunctionNames"}
    if unknown:
        raise error_param(
            f"unsupported field: functionCallingConfig.{sorted(unknown)[0]}", "toolConfig"
        )
    mode = config.get("mode", "AUTO")
    if not isinstance(mode, str):
        raise error_param("functionCallingConfig.mode must be a string", "toolConfig")
    allowed = config.get("allowedFunctionNames")
    if allowed is not None and (
        not isinstance(allowed, list) or not all(isinstance(name, str) for name in allowed)
    ):
        raise error_param("allowedFunctionNames must be an array of strings", "toolConfig")
    if mode == "AUTO":
        return "auto"
    if mode == "NONE":
        return "none"
    if mode in {"ANY", "VALIDATED", "MODE_UNSPECIFIED"}:
        if allowed and len(allowed) == 1:
            return {"type": "function", "function": {"name": allowed[0]}}
        return "required"
    raise error_param(f"unsupported functionCallingConfig mode: {mode}", "toolConfig")


def _apply_generation_config(
    config: dict[str, Any], body: dict[str, Any], field_map: dict[str, str]
) -> None:
    allowed = {
        "temperature",
        "topP",
        "topK",
        "candidateCount",
        "maxOutputTokens",
        "stopSequences",
        "responseMimeType",
        "responseSchema",
        "responseJsonSchema",
        "presencePenalty",
        "frequencyPenalty",
        "seed",
        "thinkingConfig",
    }
    unknown = sorted(set(config) - allowed)
    if unknown:
        raise error_param(f"unsupported field: generationConfig.{unknown[0]}", "generationConfig")
    if config.get("temperature") is not None:
        body["temperature"] = config["temperature"]
    if config.get("topP") is not None:
        body["top_p"] = config["topP"]
    if config.get("topK") is not None:
        body["top_k"] = validate_positive_int(config["topK"], "generationConfig.topK")
    if config.get("candidateCount") is not None:
        count = validate_positive_int(config["candidateCount"], "generationConfig.candidateCount")
        if count != 1:
            raise error_param(
                "generationConfig.candidateCount must be 1", "generationConfig.candidateCount"
            )
    if config.get("maxOutputTokens") is not None:
        body["max_tokens"] = validate_positive_int(
            config["maxOutputTokens"], "generationConfig.maxOutputTokens"
        )
    if config.get("stopSequences") is not None:
        stops = config["stopSequences"]
        if not isinstance(stops, list) or not all(isinstance(stop, str) for stop in stops):
            raise error_param("stopSequences must be an array of strings", "generationConfig")
        body["stop"] = list(stops)
    if config.get("presencePenalty") is not None:
        body["presence_penalty"] = config["presencePenalty"]
    if config.get("frequencyPenalty") is not None:
        body["frequency_penalty"] = config["frequencyPenalty"]
    if config.get("seed") is not None:
        body["seed"] = config["seed"]

    mime = config.get("responseMimeType")
    schema = config.get("responseJsonSchema", config.get("responseSchema"))
    if mime is not None and not isinstance(mime, str):
        raise error_param("responseMimeType must be a string", "generationConfig.responseMimeType")
    if mime is not None and mime not in {"application/json", "text/plain"}:
        raise error_param(
            f"unsupported responseMimeType: {mime}",
            "generationConfig.responseMimeType",
        )
    if schema is not None:
        if not isinstance(schema, dict):
            raise error_param("responseSchema must be an object", "generationConfig.responseSchema")
        normalized = _normalize_schema(schema)
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": normalized},
        }
    elif mime == "application/json":
        body["response_format"] = {"type": "json_object"}

    thinking = config.get("thinkingConfig")
    if thinking is not None:
        if not isinstance(thinking, dict):
            raise error_param("thinkingConfig must be an object", "generationConfig.thinkingConfig")
        unknown_thinking = set(thinking) - {
            "thinkingBudget",
            "thinkingLevel",
            "includeThoughts",
        }
        if unknown_thinking:
            raise error_param(
                f"unsupported field: thinkingConfig.{sorted(unknown_thinking)[0]}",
                "generationConfig.thinkingConfig",
            )
        effort: str | None = None
        level = thinking.get("thinkingLevel")
        if isinstance(level, str) and level:
            effort = level.lower()
        else:
            budget = thinking.get("thinkingBudget")
            if budget is not None:
                if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
                    raise error_param(
                        "thinkingBudget must be a non-negative integer", "thinkingConfig"
                    )
                if budget > 0:
                    effort = "low" if budget < 2048 else "medium" if budget < 8192 else "high"
        if effort:
            body["reasoning_effort"] = effort


def _normalize_schema(value: Any) -> Any:
    if isinstance(value, list):
        return [_normalize_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in {"propertyOrdering", "property_ordering", "title", "default"}:
            continue
        if key in {"properties", "$defs", "definitions"} and isinstance(item, dict):
            # These keys are caller-chosen names, not schema keywords.
            result[key] = {name: _normalize_schema(sub) for name, sub in item.items()}
        elif key == "type" and isinstance(item, str):
            result[key] = item.lower()
        else:
            result[key] = _normalize_schema(item)
    return result


def _validate_safety_settings(raw: Any) -> None:
    if not isinstance(raw, list):
        raise error_param("safetySettings must be an array", "safetySettings")
    for setting in raw:
        if not isinstance(setting, dict):
            raise error_param("safetySettings entries must be objects", "safetySettings")
        unknown = set(setting) - {"category", "threshold", "method"}
        if unknown:
            raise error_param(
                f"unsupported field in safetySettings: {sorted(unknown)[0]}", "safetySettings"
            )
        if not isinstance(setting.get("category"), str) or not isinstance(
            setting.get("threshold"), str
        ):
            raise error_param(
                "safetySettings entries need category and threshold", "safetySettings"
            )


# ── Response serialisation ──────────────────────────────────────────────────


def _gemini_finish_reason(finish_reason: str | None) -> str:
    return {
        "stop": "STOP",
        "length": "MAX_TOKENS",
        "tool_calls": "STOP",
        "function_call": "STOP",
        "content_filter": "SAFETY",
        "stop_sequence": "STOP",
    }.get(finish_reason or "", "STOP")


def _gemini_usage(usage: Any) -> dict[str, int]:
    normalized = normalize_usage(usage)
    return {
        "promptTokenCount": normalized["prompt_tokens"],
        "candidatesTokenCount": normalized["completion_tokens"],
        "totalTokenCount": normalized["total_tokens"],
    }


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


def gemini_response_from_chat(envelope: dict[str, Any], request: DialectRequest) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    text = response_text_from_chat(envelope)
    if text:
        parts.append({"text": text})
    for call in tool_calls_from_chat(envelope):
        raw_fn = call.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
        parts.append(
            {
                "functionCall": {
                    "name": str(fn.get("name") or ""),
                    "args": _parse_arguments(fn.get("arguments")),
                }
            }
        )
    return {
        "responseId": f"resp_{uuid.uuid4().hex}",
        "modelVersion": request.model,
        "candidates": [
            {
                "index": 0,
                "content": {"role": "model", "parts": parts},
                "finishReason": _gemini_finish_reason(finish_reason_from_chat(envelope)),
            }
        ],
        "usageMetadata": _gemini_usage(envelope.get("usage")),
    }


# ── Streaming ───────────────────────────────────────────────────────────────


def _gemini_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


class GeminiStreamTranslator:
    def __init__(self, request: DialectRequest, response_id: str | None = None) -> None:
        self.request = request
        self.response_id = response_id or f"resp_{uuid.uuid4().hex}"
        self.accumulator = ChatStreamAccumulator()
        self._tool_calls_emitted = False

    def start(self) -> list[str]:
        return []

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
            frames.append(
                _gemini_frame(
                    {
                        "responseId": self.response_id,
                        "modelVersion": self.request.model,
                        "candidates": [
                            {
                                "index": 0,
                                "content": {"role": "model", "parts": [{"text": text}]},
                            }
                        ],
                    }
                )
            )
        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            # Emit function calls on the final chunk where arguments are complete.
            pass
        return frames

    def finish(self) -> list[str]:
        acc = self.accumulator
        parts: list[dict[str, Any]] = []
        if not self._tool_calls_emitted and acc.tool_calls:
            self._tool_calls_emitted = True
            for call in acc.tool_call_list():
                raw_fn = call.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                parts.append(
                    {
                        "functionCall": {
                            "name": str(fn.get("name") or ""),
                            "args": _parse_arguments(fn.get("arguments")),
                        }
                    }
                )
        candidate: dict[str, Any] = {
            "index": 0,
            "content": {"role": "model", "parts": parts},
            "finishReason": _gemini_finish_reason(acc.finish_reason),
        }
        return [
            _gemini_frame(
                {
                    "responseId": self.response_id,
                    "modelVersion": self.request.model,
                    "candidates": [candidate],
                    "usageMetadata": _gemini_usage(acc.usage),
                }
            )
        ]

    def error(self, error: GatewayError) -> str:
        return stream_error_frame(error, "gemini")

    def usage(self) -> dict[str, int]:
        return normalize_usage(self.accumulator.usage)


def gemini_error_envelope(error: GatewayError) -> dict[str, Any]:
    return gemini_error_body(error)
