from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any

from opengateway.providers.base import BaseProvider, ChatRequest, ChatResponse


class OpenAIProvider(BaseProvider):
    """OpenAI-compatible provider adapter."""

    DEFAULT_BASE_URL = "https://api.openai.com/v1"
    require_done = False

    def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
        super().__init__(api_key, base_url or self.DEFAULT_BASE_URL, timeout)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def chat(self, request: ChatRequest) -> ChatResponse:
        """Send a chat completion request to OpenAI."""
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": request.messages,
            "stream": False,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        payload.update(request.extra)

        response = await self._client.post(
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()
        data = response.json()

        choice = data["choices"][0]
        message = choice.get("message") or {}
        raw_content = message.get("content")
        content = raw_content if isinstance(raw_content, str) else None
        raw_tools = message.get("tool_calls")
        tool_calls = (
            raw_tools
            if isinstance(raw_tools, list) and all(isinstance(item, dict) for item in raw_tools)
            else None
        )
        usage = data.get("usage") or {}
        return ChatResponse(
            id=data.get("id", f"chatcmpl-{uuid.uuid4().hex[:8]}"),
            model=data.get("model", request.model),
            content=content,
            usage={
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens")
                or (usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)),
            },
            finish_reason=choice.get("finish_reason"),
            tool_calls=tool_calls,
        )

    async def chat_stream(self, request: ChatRequest) -> AsyncGenerator[str, None]:
        """Send a streaming chat completion request to OpenAI.

        Yields one payload per upstream SSE event, joining consecutive
        data fields with newlines as specified by SSE.
        """
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": request.messages,
            "stream": True,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        payload.update(request.extra)

        async with self._client.stream(
            "POST",
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json=payload,
        ) as response:
            response.raise_for_status()
            # SSE uses UTF-8 regardless of the charset and permits one leading BOM.
            response.encoding = "utf-8-sig"
            data_lines: list[str] = []
            async for line in response.aiter_lines():
                if line:
                    field, _, value = line.partition(":")
                    if field == "data":
                        data_lines.append(value.removeprefix(" "))
                    continue

                data = "\n".join(data_lines)
                data_lines.clear()
                stripped_data = data.strip()
                if stripped_data == "[DONE]":
                    return
                if stripped_data:
                    yield data
            if self.require_done:
                raise RuntimeError("upstream stream ended before [DONE]")
