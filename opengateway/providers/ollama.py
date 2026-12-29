"""Keyless Ollama upstream using its OpenAI-compatible endpoint."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace

import opengateway.providers.openai as _openai
from opengateway.errors import ProviderNotConfiguredError
from opengateway.mojo_bridge.routing import resolve_route
from opengateway.providers.base import ChatRequest, ChatResponse


class OllamaProvider(_openai.OpenAIProvider):
    # Cluster-local traffic must never go through a process-wide HTTP proxy.
    trust_env = False
    require_done = True

    def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
        if not base_url:
            raise ProviderNotConfiguredError(__name__, "OLLAMA_BASE_URL")
        endpoint = base_url.rstrip("/").removesuffix("/v1")
        super().__init__("", f"{endpoint}/v1", timeout)

    @staticmethod
    def _upstream(request: ChatRequest) -> ChatRequest:
        rule, module = resolve_route(request.model)
        if not rule or module != __name__ or not rule.upstream_model:
            raise ValueError("unknown Ollama model")
        extra = request.extra.copy()
        if request.stream:
            options = extra.get("stream_options")
            extra["stream_options"] = {
                **(options if isinstance(options, dict) else {}),
                "include_usage": True,
            }
        return replace(request, model=rule.upstream_model, extra=extra)

    async def chat(self, request: ChatRequest) -> ChatResponse:
        response = await super().chat(self._upstream(request))
        return replace(response, model=request.model)

    async def chat_stream(self, request: ChatRequest) -> AsyncGenerator[str, None]:
        async with aclosing(super().chat_stream(self._upstream(request))) as stream:
            async for payload in stream:
                chunk = json.loads(payload)
                chunk["model"] = request.model
                usage = chunk.get("usage")
                if usage and not usage.get("total_tokens"):
                    usage["total_tokens"] = usage.get("prompt_tokens", 0) + usage.get(
                        "completion_tokens", 0
                    )
                yield json.dumps(chunk, separators=(",", ":"))
