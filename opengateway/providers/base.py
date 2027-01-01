from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class ChatRequest:
    """Normalised chat completion request."""

    model: str
    messages: list[dict[str, Any]]
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    stream: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChatResponse:
    """Normalised chat completion response."""

    id: str
    model: str
    content: str | None
    usage: dict[str, int]
    finish_reason: str | None = None
    tool_calls: list[dict[str, Any]] | None = None

    def openai_message(self) -> dict[str, Any]:
        """Assistant message in the OpenAI chat completion shape.

        ``content`` is null when the model returned tool calls instead of
        text. ``tool_calls`` is omitted for ordinary text completions.
        """
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        return message

    def model_dump_json(self) -> str:
        payload: dict[str, Any] = {
            "id": self.id,
            "model": self.model,
            "content": self.content,
            "usage": self.usage,
            "finish_reason": self.finish_reason,
        }
        if self.tool_calls:
            payload["tool_calls"] = self.tool_calls
        return json.dumps(payload)


class BaseProvider:
    """Base class for LLM provider adapters."""

    trust_env = True

    def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self._client = httpx.AsyncClient(timeout=timeout, trust_env=self.trust_env)

    async def chat(self, request: ChatRequest) -> ChatResponse:
        raise NotImplementedError

    async def chat_stream(self, request: ChatRequest) -> AsyncGenerator[str, None]:
        """Yield raw SSE ``data:`` payloads from the upstream, verbatim.

        Providers pass the upstream's JSON chunk through untouched so
        clients see the exact provider envelope (e.g. OpenAI's
        ``chat.completion.chunk`` with ``choices[0].delta.content``).
        The ``[DONE]`` sentinel is consumed by the provider; callers
        re-emit it after the final frame.
        """
        raise NotImplementedError
        yield  # type: ignore[unreachable]  # pragma: no cover - makes this an async generator

    async def close(self) -> None:
        await self._client.aclose()
