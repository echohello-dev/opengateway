"""DEFAULT_TIMEOUT reaches the upstream client for every provider the bridge builds."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from opengateway.config import get_settings
from opengateway.mojo_bridge import chat as chat_module
from opengateway.mojo_bridge.routing import _instantiate_provider, _provider_chat


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


_BODY: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hi"}],
}


@pytest.mark.parametrize(
    "module",
    ["opengateway.providers.openai", "opengateway.providers.anthropic"],
)
def test_instantiate_provider_uses_default_timeout(
    monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    monkeypatch.setenv("DEFAULT_TIMEOUT", "7")
    get_settings.cache_clear()

    provider = _instantiate_provider(module, _BODY)

    assert provider.timeout == 7
    assert provider._client.timeout == httpx.Timeout(7)


def test_instantiate_provider_defaults_to_sixty_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEFAULT_TIMEOUT", raising=False)
    get_settings.cache_clear()

    provider = _instantiate_provider("opengateway.providers.openai", _BODY)

    assert provider.timeout == 60


def test_provider_chat_passes_default_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEFAULT_TIMEOUT", "9")
    get_settings.cache_clear()
    seen: dict[str, Any] = {}

    class RecordingProvider:
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            seen["timeout"] = timeout

        async def chat(self, request: Any) -> Any:
            raise RuntimeError("stop after construction")

    monkeypatch.setattr(chat_module, "_load_provider_class", lambda _m: RecordingProvider)

    with pytest.raises(RuntimeError, match="stop after construction"):
        asyncio.run(_provider_chat("opengateway.providers.openai", _BODY))

    assert seen == {"timeout": 9}
