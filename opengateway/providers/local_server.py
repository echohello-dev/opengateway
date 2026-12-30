"""Shared OpenAI-compatible transport for explicitly routed local servers."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import replace
from typing import ClassVar

from opengateway.config import LocalName, get_settings
from opengateway.errors import ProviderNotConfiguredError
from opengateway.providers.base import ChatRequest, ChatResponse
from opengateway.providers.openai import OpenAIProvider


class LocalProvider(OpenAIProvider):
    server: ClassVar[LocalName]
    trust_env = False

    def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
        config = get_settings().local_servers.get(self.server)
        if config is None:
            raise ProviderNotConfiguredError(type(self).__module__)
        self.models = config.models
        key = config.api_key.get_secret_value() if config.api_key else ""
        super().__init__(key, str(config.base_url).rstrip("/"), timeout)

    def _mapped(self, request: ChatRequest) -> ChatRequest:
        return replace(request, model=self.models.get(request.model, request.model))

    async def chat(self, request: ChatRequest) -> ChatResponse:
        return await super().chat(self._mapped(request))

    def chat_stream(self, request: ChatRequest) -> AsyncGenerator[str, None]:
        return super().chat_stream(self._mapped(request))
