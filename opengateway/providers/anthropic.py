"""Translate gateway Chat Completions to Anthropic Messages."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from opengateway.config import get_settings, output_token_limit
from opengateway.errors import UpstreamError
from opengateway.providers.base import BaseProvider, ChatRequest, ChatResponse

Object = dict[str, Any]


def _blocks(content: Any) -> list[Object]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[Object] = []
    for part in content or []:
        if part["type"] == "text":
            blocks.append({"type": "text", "text": part["text"]})
        elif part["type"] == "image_url":
            url = part["image_url"]["url"]
            if url.startswith("data:"):
                mime, data = url[5:].split(";base64,", 1)
                source = {"type": "base64", "media_type": mime, "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
        else:
            raise ValueError
    return blocks


def _messages(messages: list[Object]) -> Object:
    system: list[str] = []
    turns: list[Object] = []
    for message in messages:
        role = message["role"]
        content = message.get("content")
        blocks = _blocks(content)
        if role in ("system", "developer"):
            system.extend(block["text"] for block in blocks)
            continue
        if role == "tool":
            role = "user"
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": message["tool_call_id"],
                    "content": content if isinstance(content, str) else blocks,
                }
            ]
        elif role == "assistant":
            for call in message.get("tool_calls") or []:
                function = call["function"]
                args = json.loads(function["arguments"])
                if not isinstance(args, dict):
                    raise ValueError
                blocks.append(
                    {"type": "tool_use", "id": call["id"], "name": function["name"], "input": args}
                )
        elif role != "user":
            raise ValueError
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})
    for turn in turns:
        parts = turn["content"]
        if len(parts) == 1 and parts[0]["type"] == "text":
            turn["content"] = parts[0]["text"]
    result: Object = {"messages": turns}
    if system:
        result["system"] = "\n\n".join(system)
    return result


def _tools(extra: Object) -> Object:
    tools = []
    for spec in extra.get("tools") or []:
        if spec["type"] != "function":
            raise ValueError
        function = spec["function"]
        tool = {
            "name": function["name"],
            "input_schema": function.get("parameters", {"type": "object", "properties": {}}),
        }
        if function.get("description") is not None:
            tool["description"] = function["description"]
        tools.append(tool)
    if not tools:
        return {}
    result: Object = {"tools": tools}
    choice = extra.get("tool_choice")
    parallel = extra.get("parallel_tool_calls")
    if choice is not None or parallel is not None:
        native: Object
        if isinstance(choice, dict):
            native = {"type": "tool", "name": choice["function"]["name"]}
        else:
            native = {
                "type": {None: "auto", "auto": "auto", "none": "none", "required": "any"}[choice]
            }
        if parallel is not None and native["type"] != "none":
            native["disable_parallel_tool_use"] = not parallel
        result["tool_choice"] = native
    return result


def _payload(request: ChatRequest, stream: bool) -> Object:
    extra = request.extra
    try:
        body: Object = {
            "model": request.model.removeprefix("anthropic/"),
            "max_tokens": output_token_limit(
                next((r for r in get_settings().routes if r.model == request.model), None),
                request.max_tokens,
                extra.get("max_completion_tokens"),
            ),
            "stream": stream,
            **_messages(request.messages),
            **_tools(extra),
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if stop := extra.get("stop"):
            body["stop_sequences"] = [stop] if isinstance(stop, str) else stop
        return body
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise RuntimeError("Invalid Anthropic chat request") from exc


def _usage(raw: Object) -> dict[str, int]:
    prompt = sum(
        raw.get(key, 0)
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    output = raw.get("output_tokens", 0)
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output}


def _finish(reason: str | None) -> str:
    if reason == "tool_use":
        return "tool_calls"
    if reason in ("max_tokens", "model_context_window_exceeded"):
        return "length"
    if reason == "refusal":
        return "content_filter"
    return "stop"


def _check_error(event: Object, request: httpx.Request) -> None:
    # An SSE error can arrive after HTTP 200. Preserve the router's status policy.
    if event.get("type") == "error":
        kind = event["error"]["type"]
        status = {
            "overloaded_error": 529,
            "api_error": 500,
            "rate_limit_error": 429,
            "timeout_error": 504,
        }.get(kind, 400)
        httpx.Response(status, request=request).raise_for_status()


class AnthropicProvider(BaseProvider):
    DEFAULT_BASE_URL = "https://api.anthropic.com/v1"

    def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
        super().__init__(api_key, (base_url or self.DEFAULT_BASE_URL).rstrip("/"), timeout)
        self._headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}

    async def chat(self, request: ChatRequest) -> ChatResponse:
        response = await self._client.post(
            f"{self.base_url}/messages", headers=self._headers, json=_payload(request, False)
        )
        response.raise_for_status()
        try:
            data = response.json()
            _check_error(data, response.request)
            texts = []
            calls = []
            for block in data["content"]:
                if block["type"] == "text":
                    texts.append(block["text"])
                elif block["type"] == "tool_use":
                    calls.append(
                        {
                            "type": "function",
                            "id": block["id"],
                            "function": {
                                "name": block["name"],
                                "arguments": json.dumps(block["input"]),
                            },
                        }
                    )
            return ChatResponse(
                id=data["id"],
                model=data.get("model", request.model),
                content="".join(texts) if texts else None,
                tool_calls=calls or None,
                usage=_usage(data.get("usage", {})),
                finish_reason=_finish(data.get("stop_reason")),
            )
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            raise UpstreamError("Invalid Anthropic response", "upstream_invalid_response") from exc

    async def chat_stream(self, request: ChatRequest) -> AsyncGenerator[str, None]:
        async with self._client.stream(
            "POST", f"{self.base_url}/messages", headers=self._headers, json=_payload(request, True)
        ) as response:
            response.raise_for_status()
            try:
                async for chunk in _chunks(response, request):
                    yield chunk
            except (TypeError, KeyError, ValueError, AttributeError) as exc:
                raise UpstreamError(
                    "Invalid Anthropic stream", "upstream_invalid_response"
                ) from exc


async def _events(response: httpx.Response) -> AsyncGenerator[Object, None]:
    response.encoding = "utf-8-sig"
    lines: list[str] = []
    async for line in response.aiter_lines():
        if not line and lines:
            yield json.loads("\n".join(lines))
            lines.clear()
        elif line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))


async def _chunks(response: httpx.Response, request: ChatRequest) -> AsyncGenerator[str, None]:
    header: Object = {"object": "chat.completion.chunk", "created": int(time.time())}
    usage: Object = {}
    indices: dict[int, int] = {}
    pending_inputs: dict[int, Object] = {}
    reason = None

    def chunk(delta: Object, finish: str | None = None) -> str:
        return json.dumps(
            {**header, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        )

    def arguments(index: int, fragment: str) -> str:
        return chunk(
            {"tool_calls": [{"index": indices[index], "function": {"arguments": fragment}}]}
        )

    async for event in _events(response):
        _check_error(event, response.request)
        kind = event["type"]
        if kind == "message_start":
            message = event["message"]
            header.update(id=message["id"], model=message.get("model", request.model))
            usage.update(message.get("usage", {}))
            yield chunk({"role": "assistant"})
        elif kind == "content_block_start":
            block = event["content_block"]
            if block["type"] == "tool_use":
                pending_inputs[event["index"]] = block.get("input", {})
                index = indices[event["index"]] = len(indices)
                yield chunk(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": block["id"],
                                "type": "function",
                                "function": {"name": block["name"], "arguments": ""},
                            }
                        ]
                    }
                )
            elif block["type"] == "text" and block.get("text"):
                yield chunk({"content": block["text"]})
        elif kind == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta":
                yield chunk({"content": delta["text"]})
            elif delta["type"] == "input_json_delta" and (fragment := delta["partial_json"]):
                pending_inputs.pop(event["index"], None)
                yield arguments(event["index"], fragment)
        elif kind == "content_block_stop" and event["index"] in pending_inputs:
            # A parameterless call may have no JSON deltas at all.
            yield arguments(event["index"], json.dumps(pending_inputs.pop(event["index"])))
        elif kind == "message_delta":
            reason = event["delta"].get("stop_reason") or reason
            usage.update(event.get("usage", {}))
        elif kind == "message_stop":
            yield chunk({}, _finish(reason))
            if (request.extra.get("stream_options") or {}).get("include_usage"):
                yield json.dumps({**header, "choices": [], "usage": _usage(usage)})
            return
    raise httpx.ReadError("Anthropic stream ended before message_stop", request=response.request)
