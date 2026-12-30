"""Provider retry policy tests: backoff, jitter, Retry-After and amplification."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    chat_stream_with_fallback,
    chat_with_fallback,
)
from opengateway.retry import (
    RetryController,
    RetryPolicy,
    parse_retry_after,
)


class _FixedUniform:
    def __init__(self, value: float) -> None:
        self.value = value

    def uniform(self, _start: float, _end: float) -> float:
        return self.value


def _status_error(status: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://upstream.test/v1/chat/completions")
    response = httpx.Response(status, request=request, headers=headers or {})
    return httpx.HTTPStatusError("upstream", request=request, response=response)


def test_backoff_base_cap_and_jitter() -> None:
    policy = RetryPolicy(base_delay_seconds=0.25, max_delay_seconds=8.0, jitter_fraction=0.0)
    assert policy.compute_delay(0) == 0.25
    assert policy.compute_delay(1) == 0.5
    assert policy.compute_delay(4) == 4.0
    assert policy.compute_delay(10) == 8.0

    jittered_high = RetryPolicy(jitter_fraction=0.25).compute_delay(
        0,
        rng=_FixedUniform(0.25),  # type: ignore[arg-type]
    )
    jittered_low = RetryPolicy(jitter_fraction=0.25).compute_delay(
        0,
        rng=_FixedUniform(-0.25),  # type: ignore[arg-type]
    )
    assert jittered_high == pytest.approx(0.3125)
    assert jittered_low == pytest.approx(0.1875)
    # Cap applies after jitter too.
    capped = RetryPolicy(jitter_fraction=0.25).compute_delay(
        10,
        rng=_FixedUniform(0.25),  # type: ignore[arg-type]
    )
    assert capped == 8.0
    assert RetryPolicy(base_delay_seconds=0.0).compute_delay(0) == 0.0


def test_parse_retry_after_headers_and_dates() -> None:
    assert parse_retry_after(_status_error(429, {"retry-after-ms": "1500"})) == (
        1.5,
        "retry-after-ms",
    )
    assert parse_retry_after(_status_error(429, {"x-ms-retry-after-ms": "250"})) == (
        0.25,
        "x-ms-retry-after-ms",
    )
    assert parse_retry_after(_status_error(429, {"Retry-After": "3"})) == (
        3.0,
        "retry-after",
    )
    future = datetime.now(UTC) + timedelta(seconds=5)
    date_value = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
    parsed = parse_retry_after(_status_error(429, {"Retry-After": date_value}))
    assert parsed is not None
    assert parsed[1] == "retry-after"
    assert 3.0 <= parsed[0] <= 6.0
    assert parse_retry_after(_status_error(429, {"Retry-After": "nonsense"})) == (None, None)
    assert parse_retry_after(httpx.ConnectError("down")) == (None, None)


def test_retry_controller_honours_retry_after_and_budget() -> None:
    now = [1000.0]
    policy = RetryPolicy(
        base_delay_seconds=1.0,
        max_delay_seconds=8.0,
        jitter_fraction=0.0,
        time_budget_seconds=1.5,
    )
    controller = RetryController(policy, clock=lambda: now[0])
    first = controller.plan(_status_error(503))
    assert first.should_wait is True
    assert first.delay_seconds == 1.0
    assert first.source == "backoff"

    # Remaining planned budget is 0.5s, next exponential wait is 2s -> skip.
    now[0] += 1.0
    second = controller.plan(_status_error(503))
    assert second.should_wait is False
    assert second.skipped_reason == "retry_budget_exhausted"
    assert second.skipped_seconds == 2.0

    # A Retry-After hint longer than the remaining budget is skipped.
    hint_controller = RetryController(policy, clock=lambda: 1000.0)
    skipped = hint_controller.plan(_status_error(429, {"retry-after-ms": "5000"}))
    assert skipped.should_wait is False
    assert skipped.skipped_reason == "retry_hint_exceeds_budget"
    assert skipped.retry_after_seconds == 5.0
    metadata = skipped.to_metadata()
    assert metadata["retry_skipped_reason"] == "retry_hint_exceeds_budget"

    # A hint within budget is used instead of backoff.
    hint_controller2 = RetryController(policy, clock=lambda: 1000.0)
    honoured = hint_controller2.plan(_status_error(429, {"retry-after": "0.4"}))
    assert honoured.should_wait is True
    assert honoured.source == "retry-after"
    assert honoured.delay_seconds == 0.4


def _patch_provider(monkeypatch: pytest.MonkeyPatch, attr_module: str, provider_cls: Any) -> None:
    import importlib

    module = importlib.import_module(attr_module)
    monkeypatch.setattr(module, "OpenAIProvider", provider_cls)


@pytest.mark.asyncio
async def test_same_target_retry_honours_retry_after_and_records_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    calls = {"count": 0}

    class _Provider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["count"] += 1
            if calls["count"] == 1:
                raise _status_error(429, {"retry-after-ms": "50"})
            return ChatResponse(
                id="chatcmpl-ok",
                model=request.model,
                content="ok",
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", _Provider)
    waits: list[float] = []

    async def fake_wait(delay: float, *, cancel: Any = None) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr("opengateway.mojo_bridge.routing.wait_for_retry", fake_wait)
    attempts: list[dict[str, Any]] = []
    result, used = await chat_with_fallback(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        primary_module="opengateway.providers.openai",
        fallback_module=None,
        attempts=attempts,
    )
    assert used == "opengateway.providers.openai"
    assert "ok" in json.dumps(result)
    assert calls["count"] == 2
    assert waits == [0.05]
    assert attempts[0]["attempt"] == 1
    assert attempts[0]["same_target_retry"] is True
    assert attempts[0]["retry_wait_ms"] == 50.0
    assert attempts[0]["retry_wait_source"] == "retry-after"
    assert attempts[0]["retry_after_seconds"] == 0.05
    assert attempts[1]["outcome"] == "success"
    assert attempts[1]["attempt"] == 2


@pytest.mark.asyncio
async def test_fallback_is_not_amplified_when_another_target_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    calls = {"openai": 0, "anthropic": 0}

    class _Primary(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["openai"] += 1
            raise _status_error(503)

        async def close(self) -> None:
            return None

    class _Fallback(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["anthropic"] += 1
            return ChatResponse(
                id="chatcmpl-fb",
                model=request.model,
                content="fallback",
                usage={"total_tokens": 1},
                finish_reason="stop",
            )

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", _Primary)
    import opengateway.providers.anthropic as anthropic_mod

    monkeypatch.setattr(anthropic_mod, "AnthropicProvider", _Fallback)
    waits: list[float] = []

    async def fake_wait(delay: float, *, cancel: Any = None) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr("opengateway.mojo_bridge.routing.wait_for_retry", fake_wait)
    attempts: list[dict[str, Any]] = []
    _result, used = await chat_with_fallback(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        primary_module="opengateway.providers.openai",
        fallback_module="opengateway.providers.anthropic",
        attempts=attempts,
    )
    assert used == "opengateway.providers.anthropic"
    assert calls == {"openai": 1, "anthropic": 1}
    assert waits == []
    assert [item["provider"] for item in attempts] == ["openai", "anthropic"]


@pytest.mark.asyncio
async def test_retry_hint_exceeding_budget_skips_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    calls = {"count": 0}

    class _Provider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["count"] += 1
            raise _status_error(429, {"retry-after": "120"})

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", _Provider)
    waits: list[float] = []

    async def fake_wait(delay: float, *, cancel: Any = None) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr("opengateway.mojo_bridge.routing.wait_for_retry", fake_wait)
    attempts: list[dict[str, Any]] = []
    with pytest.raises(RuntimeError):
        await chat_with_fallback(
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
            attempts=attempts,
        )
    assert calls["count"] == 1
    assert waits == []
    assert attempts[0]["retry_skipped_reason"] == "retry_hint_exceeds_budget"
    assert attempts[0]["retry_skipped_ms"] == 120000.0


@pytest.mark.asyncio
async def test_streaming_retries_only_before_first_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    calls = {"count": 0}

    class _Provider(BaseProvider):
        async def chat_stream(self, request: Any):
            calls["count"] += 1
            if calls["count"] == 1:
                raise _status_error(503)
            yield '{"choices":[{"delta":{"content":"ok"}}]}'

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", _Provider)
    waits: list[float] = []

    async def fake_wait(delay: float, *, cancel: Any = None) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr("opengateway.mojo_bridge.routing.wait_for_retry", fake_wait)
    attempts: list[dict[str, Any]] = []
    frames: list[str] = []
    async for frame in chat_stream_with_fallback(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        primary_module="opengateway.providers.openai",
        fallback_module=None,
        cancel=__import__("threading").Event(),
        attempts=attempts,
    ):
        frames.append(frame)
    assert calls["count"] == 2
    assert len(waits) == 1
    assert frames == ['{"choices":[{"delta":{"content":"ok"}}]}']
    assert attempts[0]["retry_wait_ms"] is not None
    assert attempts[0]["same_target_retry"] is True


@pytest.mark.asyncio
async def test_streaming_does_not_retry_after_first_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    calls = {"count": 0}

    class _Provider(BaseProvider):
        async def chat_stream(self, request: Any):
            calls["count"] += 1
            yield '{"choices":[{"delta":{"content":"partial"}}]}'
            raise _status_error(503)

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", _Provider)
    waits: list[float] = []

    async def fake_wait(delay: float, *, cancel: Any = None) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr("opengateway.mojo_bridge.routing.wait_for_retry", fake_wait)
    frames: list[str] = []
    with pytest.raises(StreamFallbackError):
        async for frame in chat_stream_with_fallback(
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
            cancel=__import__("threading").Event(),
        ):
            frames.append(frame)
    assert calls["count"] == 1
    assert waits == []
    assert len(frames) == 1


def test_retry_policy_defaults_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.config import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0.1")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "2")
    monkeypatch.setenv("RETRY_JITTER_FRACTION", "0.1")
    monkeypatch.setenv("RETRY_TIME_BUDGET_SECONDS", "5")
    monkeypatch.setenv("RETRY_SAME_TARGET_ATTEMPTS", "2")
    get_settings.cache_clear()
    policy = RetryPolicy.from_settings(get_settings())
    assert policy.base_delay_seconds == 0.1
    assert policy.max_delay_seconds == 2.0
    assert policy.jitter_fraction == 0.1
    assert policy.time_budget_seconds == 5.0
    assert policy.same_target_attempts == 2
