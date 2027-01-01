"""Tests for single-hop provider fallback routing (issue #4).

Fallback retries only on retryable failures (5xx, 429, connection /
timeout errors). 4xx other than 429 (auth, validation, schema) do not
trigger a fallback. Streaming falls back only before the first frame
is queued — mid-stream errors are surfaced, not silently swapped.
"""

from __future__ import annotations

import json
import sys
import types
from typing import Any

import httpx
import pytest

from opengateway.errors import upstream_stream_error_frame
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    chat_stream_with_fallback,
    chat_with_fallback,
    is_retryable_error,
)


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Any:
    from opengateway.config import get_settings
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


ROUTES = [
    {
        "model": "gpt-4o",
        "primary": "openai",
        "fallback": "anthropic",
        "input_price_per_1k": 0.0025,
        "output_price_per_1k": 0.01,
    },
    {
        "model": "no-fallback-model",
        "primary": "openai",
        "input_price_per_1k": 0.0025,
        "output_price_per_1k": 0.01,
    },
]


def _set_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUTES_JSON", json.dumps(ROUTES))


class _FakeStore:
    def __init__(self, records: dict[str, Any]) -> None:
        self._records = records

    def lookup(self, key_hash: str) -> Any:
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:  # pragma: no cover
        pass


def _fake_record(**overrides: Any) -> Any:
    from opengateway.mojo_bridge.db import VirtualKeyRecord

    defaults: dict[str, Any] = {
        "key_id": "vk_test",
        "name": "test-key",
        "is_admin": False,
        "models": None,
        "max_budget": None,
        "budget_used": 0.0,
        "max_cost_usd": None,
        "tpm_limit": None,
        "rpm_limit": None,
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


def _register_provider(
    module_name: str,
    *,
    chat_behaviour: Any,
    chunks: list[str] | None = None,
) -> None:
    """Install a stub provider module so the bridge resolves a class.

    ``chat_behaviour`` is one of:
      - a ``BaseException`` instance/cls to raise from ``chat()``
      - a ``ChatResponse`` to return from ``chat()``
      - a callable ``(request) -> ChatResponse``

    The fake lives at ``module_name``. The caller is responsible for
    setting an env var (e.g. ``OPENAI_API_KEY``) so the bridge's API
    key lookup for the *real* provider at the same long name doesn't
    fail. For tests that don't go through the routing layer (i.e. call
    ``_provider_chat`` directly with the fake's module name), the key
    isn't checked.
    """
    from opengateway.providers.base import BaseProvider, ChatResponse

    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            if isinstance(chat_behaviour, BaseException):
                raise chat_behaviour
            if callable(chat_behaviour):
                return chat_behaviour(request)
            return chat_behaviour

        async def chat_stream(self, request: Any):
            if chunks is None:
                return
            for text in chunks:
                yield text

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    class_name = module_name.rsplit(".", 1)[-1].capitalize() + "Provider"
    setattr(module, class_name, FakeProvider)
    sys.modules[module_name] = module


# ── is_retryable_error ─────────────────────────────────────────────────────


def test_is_retryable_error_classifies_5xx() -> None:
    request = httpx.Request("POST", "https://example.com/v1/chat/completions")
    response = httpx.Response(503, request=request)
    exc = httpx.HTTPStatusError("boom", request=request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_error_classifies_429() -> None:
    request = httpx.Request("POST", "https://example.com")
    response = httpx.Response(429, request=request)
    exc = httpx.HTTPStatusError("rate", request=request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_error_rejects_4xx_other_than_429() -> None:
    request = httpx.Request("POST", "https://example.com")
    response = httpx.Response(401, request=request)
    exc = httpx.HTTPStatusError("auth", request=request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_error_classifies_connection_errors() -> None:
    """Connection and timeout failures are retryable on httpx 0.28.

    ``ConnectTimeout`` is not a ``ConnectError``. ``ReadError`` and
    ``WriteError`` are not either. All three must still fall back.
    """
    assert is_retryable_error(httpx.ConnectError("nope"))
    assert is_retryable_error(httpx.ReadError("reset"))
    assert is_retryable_error(httpx.WriteError("reset"))
    assert is_retryable_error(httpx.ConnectTimeout("slow-connect"))
    assert is_retryable_error(httpx.ReadTimeout("slow"))
    assert is_retryable_error(httpx.WriteTimeout("slow-write"))
    assert is_retryable_error(httpx.PoolTimeout("pool"))
    assert is_retryable_error(httpx.RemoteProtocolError("malformed"))
    assert is_retryable_error(ConnectionError("reset"))


def test_is_retryable_error_rejects_non_transient_transport_errors() -> None:
    """Client-side and post-response transport errors do not fall back."""
    assert is_retryable_error(httpx.CloseError("close")) is False
    assert is_retryable_error(httpx.LocalProtocolError("client")) is False
    assert is_retryable_error(httpx.DecodingError("decode")) is False
    assert is_retryable_error(httpx.UnsupportedProtocol("ftp://example.com")) is False


# ── chat_with_fallback (non-streaming) ─────────────────────────────────────


def test_chat_falls_back_on_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary 5xx → fallback succeeds, response shape preserved."""
    from opengateway.providers.base import ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(503, request=request)
    primary_exc = httpx.HTTPStatusError("server", request=request, response=response)

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> Any:
            raise primary_exc

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-fb",
                model=request.model,
                content="fallback-ok",
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    import asyncio

    result, used = asyncio.run(
        chat_with_fallback(
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module="opengateway.providers.anthropic",
        )
    )
    assert used == "opengateway.providers.anthropic"
    assert "fallback-ok" in json.dumps(result)


def test_chat_falls_back_on_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connect timeout is retryable even though it is not a ConnectError."""
    from opengateway.providers.base import BaseProvider, ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod

    class _Timeout(BaseProvider):
        async def chat(self, request: Any) -> Any:
            raise httpx.ConnectTimeout("timed out")

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-timeout-fb",
                model=request.model,
                content="fallback-after-timeout",
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Timeout)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    import asyncio

    result, used = asyncio.run(
        chat_with_fallback(
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module="opengateway.providers.anthropic",
        )
    )
    assert used == "opengateway.providers.anthropic"
    assert "fallback-after-timeout" in json.dumps(result)


def test_chat_does_not_fall_back_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-retryable failure (400) does NOT trigger fallback."""
    from opengateway.providers.base import BaseProvider, ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(400, request=request)
    primary_exc = httpx.HTTPStatusError("bad request", request=request, response=response)

    fallback_called = {"count": 0}

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_exc

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            fallback_called["count"] += 1
            return ChatResponse(
                id="x", model=request.model, content="x", usage={}, finish_reason="stop"
            )

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    import asyncio

    # Bridge contract: non-retryable upstream failure surfaces as a
    # RuntimeError so the mapper emits a 502 upstream_error envelope.
    # The original exception is preserved in the chain.
    with pytest.raises(RuntimeError, match="upstream provider .* returned 400"):
        asyncio.run(
            chat_with_fallback(
                body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                primary_module="opengateway.providers.openai",
                fallback_module="opengateway.providers.anthropic",
            )
        )
    assert fallback_called["count"] == 0


def test_chat_no_fallback_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    """No fallback in the route → primary failure surfaces directly."""
    request = httpx.Request("POST", "https://api.openai.com")
    response = httpx.Response(500, request=request)
    primary_exc = httpx.HTTPStatusError("boom", request=request, response=response)

    _set_routes(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    # Swap OpenAIProvider for a fake that raises our prebuilt exc.
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider, ChatResponse

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_exc

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)

    import asyncio

    with pytest.raises(RuntimeError, match="upstream provider .* failed"):
        asyncio.run(
            chat_with_fallback(
                body={
                    "model": "no-fallback-model",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                primary_module="opengateway.providers.openai",
                fallback_module=None,
            )
        )


# ── End-to-end via handle_chat ────────────────────────────────────────────


def test_handle_chat_uses_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(502, request=request)
    primary_exc = httpx.HTTPStatusError("bad gateway", request=request, response=response)

    # Primary 502 on openai (retryable → falls back), anthropic returns ok.
    import opengateway.providers.anthropic as anthropic_mod  # noqa: F401
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider, ChatResponse

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_exc

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="x",
                model=request.model,
                content="via-anthropic",
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)

    # The route's fallback is "anthropic", so the module path resolves
    # to ``opengateway.providers.anthropic``. We swap AnthropicProvider
    # for our _Ok fake so it returns success.
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    envelope = handle_chat(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 200
    assert "via-anthropic" in envelope["body"]


def test_handle_chat_returns_502_when_both_providers_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge maps both-providers-failed to a 502 envelope."""
    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    store = _FakeStore({_hash_key("sk-og-tenant"): _fake_record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    request = httpx.Request("POST", "https://api.example.com")
    response = httpx.Response(500, request=request)
    both_exc = httpx.HTTPStatusError("boom", request=request, response=response)

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider, ChatResponse

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise both_exc

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Boom)

    envelope = handle_chat(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-og-tenant",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 502
    assert "upstream_error" in envelope["body"]


def test_handle_chat_fallback_without_key_stays_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing fallback key after the primary fails stays 502, not 503."""
    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider, ChatResponse

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise httpx.ConnectError("primary down")

        async def chat_stream(self, request: Any):
            if False:
                yield ""

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)

    envelope = handle_chat(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 502
    assert "upstream_error" in envelope["body"]
    assert "configuration_error" not in envelope["body"]


# ── Streaming fallback ─────────────────────────────────────────────────────


def _drain_stream(handle: Any) -> list[str]:
    frames: list[str] = []
    for _ in range(100):
        code, payload = handle.next_chunk(1.0)
        if code == 2:
            return frames
        if payload:
            frames.append(payload)
    raise AssertionError("stream never reached EOF")


@pytest.mark.parametrize(
    ("primary_frames", "expected_frame"),
    [
        pytest.param([], "frame-from-anthropic", id="before-first-frame"),
        pytest.param(["frame-from-openai"], "frame-from-openai", id="after-first-frame"),
    ],
)
def test_stream_falls_back_only_before_first_frame(
    monkeypatch: pytest.MonkeyPatch, primary_frames: list[str], expected_frame: str
) -> None:
    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider

    class _Boom(BaseProvider):
        async def chat_stream(self, request: Any):
            for frame in primary_frames:
                yield frame
            raise httpx.ReadTimeout("primary stopped sending frames")

    class _Ok(BaseProvider):
        async def chat_stream(self, request: Any):
            yield "frame-from-anthropic"

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    envelope = handle_chat_stream(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )
    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    # A primary that dies after its first frame cannot fall back; the
    # failure is reported in-stream in the Chat Completions shape (#127).
    errors = [frame for frame in frames if '"error"' in frame]
    assert len(errors) == (1 if expected_frame == "frame-from-openai" else 0)
    assert [f for f in frames if f not in errors] == [
        f"data: {expected_frame}\n\n",
        "data: [DONE]\n\n",
    ]
    if errors:
        assert json.loads(errors[0].removeprefix("data: "))["error"]["code"] == "upstream_timeout"


def test_stream_does_not_swallow_non_retryable_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mid-stream or pre-stream non-retryable errors surface as StreamFallbackError."""
    import asyncio

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")

    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider, ChatResponse

    class _Bad(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:  # pragma: no cover
            raise NotImplementedError

        async def chat_stream(self, request: Any):
            raise ValueError("bad payload")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Bad)

    import threading

    cancel = threading.Event()

    async def collect() -> None:
        async for _ in chat_stream_with_fallback(
            body={"model": "x", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
            cancel=cancel,
        ):
            pass

    with pytest.raises(StreamFallbackError) as ei:
        asyncio.run(collect())
    assert ei.value.on_fallback is False


# ── FastAPI server parity (issue #61) ──────────────────────────────────────


@pytest.mark.parametrize(
    "primary_error",
    [
        pytest.param(
            httpx.HTTPStatusError(
                "unavailable",
                request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
                response=httpx.Response(503),
            ),
            id="http-503",
        ),
        pytest.param(
            httpx.HTTPStatusError(
                "rate-limited",
                request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
                response=httpx.Response(429),
            ),
            id="http-429",
        ),
        pytest.param(httpx.ConnectError("connection refused"), id="connect-error"),
    ],
)
def test_fastapi_chat_uses_fallback_on_retryable_error(
    monkeypatch: pytest.MonkeyPatch, primary_error: Exception
) -> None:
    """FastAPI retries once on the configured fallback and closes both providers."""
    from fastapi.testclient import TestClient

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider, ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    closed: list[str] = []

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_error

        async def close(self) -> None:
            closed.append("primary")

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-fb",
                model=request.model,
                content="via-anthropic",
                usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                finish_reason="stop",
            )

        async def close(self) -> None:
            closed.append("fallback")

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "via-anthropic"
    assert closed == ["primary", "fallback"]


def test_fastapi_chat_does_not_fall_back_on_400_and_returns_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-retryable upstream 4xx returns 502 without invoking the fallback."""
    from fastapi.testclient import TestClient

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider, ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    fallback_calls = 0
    bad_req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    primary_exc = httpx.HTTPStatusError(
        "bad request", request=bad_req, response=httpx.Response(400, request=bad_req)
    )

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise primary_exc

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            nonlocal fallback_calls
            fallback_calls += 1
            return ChatResponse(
                id="x", model=request.model, content="x", usage={}, finish_reason="stop"
            )

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 502
    assert fallback_calls == 0


@pytest.mark.parametrize("model", ["gpt-4o", "no-fallback-model"])
def test_fastapi_chat_returns_502_when_upstream_exhausted(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """FastAPI maps exhausted primary (and fallback, when set) to 502, not 500."""
    from fastapi.testclient import TestClient

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider, ChatResponse

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    class _Boom(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise httpx.ConnectError("upstream down")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Boom)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 502


@pytest.mark.parametrize(
    ("primary_frames", "expected_frame", "expected_fallback_calls", "expected_closed"),
    [
        pytest.param(
            [],
            "frame-from-anthropic",
            1,
            ["primary", "fallback"],
            id="before-first-frame",
        ),
        pytest.param(
            ["frame-from-openai"],
            "frame-from-openai",
            0,
            ["primary"],
            id="after-first-frame",
        ),
    ],
)
def test_fastapi_stream_falls_back_only_before_first_frame(
    monkeypatch: pytest.MonkeyPatch,
    primary_frames: list[str],
    expected_frame: str,
    expected_fallback_calls: int,
    expected_closed: list[str],
) -> None:
    """FastAPI streams fall back before the first frame, never mid-stream."""
    from fastapi.testclient import TestClient

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    fallback_calls = 0
    closed: list[str] = []

    class _Boom(BaseProvider):
        async def chat_stream(self, request: Any):
            for frame in primary_frames:
                yield frame
            raise httpx.ReadTimeout("primary stopped sending frames")

        async def close(self) -> None:
            closed.append("primary")

    class _Ok(BaseProvider):
        async def chat_stream(self, request: Any):
            nonlocal fallback_calls
            fallback_calls += 1
            yield "frame-from-anthropic"

        async def close(self) -> None:
            closed.append("fallback")

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    frames = response.text.split("\n\n")[:-1]
    errors = [frame for frame in frames if '"error"' in frame]
    assert len(errors) == (1 if expected_frame == "frame-from-openai" else 0)
    assert [f for f in frames if f not in errors] == [f"data: {expected_frame}", "data: [DONE]"]
    if errors:
        assert response.text.endswith(upstream_stream_error_frame(code="upstream_timeout"))
    assert fallback_calls == expected_fallback_calls
    assert closed == expected_closed


def test_fastapi_stream_returns_502_on_non_retryable_pre_stream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-retryable failure before the first frame returns 502, not an empty 200 stream."""
    from fastapi.testclient import TestClient

    import opengateway.providers.anthropic as anthropic_mod
    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")

    fallback_calls = 0
    bad_req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    primary_exc = httpx.HTTPStatusError(
        "bad request", request=bad_req, response=httpx.Response(400, request=bad_req)
    )

    class _Boom(BaseProvider):
        async def chat_stream(self, request: Any):
            raise primary_exc
            yield ""  # pragma: no cover

        async def close(self) -> None:
            return None

    class _Ok(BaseProvider):
        async def chat_stream(self, request: Any):
            nonlocal fallback_calls
            fallback_calls += 1
            yield "frame-from-anthropic"

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)
    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Ok)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 502
    assert fallback_calls == 0


def test_fastapi_stream_returns_502_when_fallback_unconfigured_or_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When primary fails before the first frame and fallback has no key, return 502."""
    from fastapi.testclient import TestClient

    import opengateway.providers.openai as openai_mod
    from opengateway.main import app
    from opengateway.providers.base import BaseProvider

    _set_routes(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class _Boom(BaseProvider):
        async def chat_stream(self, request: Any):
            raise httpx.ConnectError("primary down")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            return None

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Boom)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": "Bearer sk-root-good"},
        )

    assert response.status_code == 502
