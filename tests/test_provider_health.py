"""Provider/deployment health, attribution and circuit breaker tests."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from opengateway.health import (
    HealthPolicy,
    HealthTracker,
    classify_failure_attribution,
    deployment_key,
    get_health_tracker,
)
from opengateway.mojo_bridge.routing import chat_with_fallback


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://upstream.test/v1/chat/completions")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("upstream", request=request, response=response)


def test_failure_attribution_separates_caller_credential_and_deployment() -> None:
    assert classify_failure_attribution(_http_error(400)) == "caller"
    assert classify_failure_attribution(_http_error(404)) == "caller"
    assert classify_failure_attribution(_http_error(422)) == "caller"
    assert classify_failure_attribution(_http_error(401)) == "credential"
    assert classify_failure_attribution(_http_error(403)) == "credential"
    assert classify_failure_attribution(_http_error(429)) == "deployment"
    assert classify_failure_attribution(_http_error(503)) == "deployment"
    assert classify_failure_attribution(_http_error(408)) == "deployment"
    assert classify_failure_attribution(httpx.ReadTimeout("slow")) == "deployment"
    assert classify_failure_attribution(httpx.ConnectError("down")) == "deployment"


def test_caller_and_credential_failures_do_not_open_breaker() -> None:
    now = [0.0]
    tracker = HealthTracker(
        HealthPolicy(
            failure_rate_threshold=0.5,
            min_requests=2,
            consecutive_failure_threshold=2,
            cooldown_seconds=10.0,
        ),
        clock=lambda: now[0],
    )
    for _ in range(10):
        tracker.record_failure("openai:gpt-4o", attribution="caller")
        tracker.record_failure("openai:gpt-4o", attribution="credential")
    snap = tracker.snapshot()["openai:gpt-4o"]
    assert snap["state"] == "closed"
    assert snap["failures"] == 0
    assert snap["failure_rate"] == 0.0
    assert snap["caller_errors"] == 10
    assert snap["credential_errors"] == 10
    allowed, reason = tracker.allow_request("openai:gpt-4o")
    assert allowed is True
    assert reason == "closed"


def test_percentage_threshold_requires_minimum_volume_and_cools_down() -> None:
    now = [100.0]
    tracker = HealthTracker(
        HealthPolicy(
            failure_rate_threshold=0.5,
            min_requests=4,
            consecutive_failure_threshold=10,
            cooldown_seconds=10.0,
            max_cooldown_seconds=60.0,
        ),
        clock=lambda: now[0],
    )
    target = "anthropic:claude"
    tracker.record_success(target)
    tracker.record_failure(target, attribution="deployment")
    tracker.record_failure(target, attribution="deployment")
    # Only 3 samples; below min_requests even though rate >= threshold.
    assert tracker.peek_state(target) == "closed"
    tracker.record_success(target)
    tracker.record_failure(target, attribution="deployment")
    # 4 samples, 3/4 failures >= 0.5 -> open.
    assert tracker.peek_state(target) == "open"
    allowed, reason = tracker.allow_request(target)
    assert allowed is False
    assert reason == "open"

    # Cooldown expiry transitions to half-open and admits one probe.
    now[0] = 111.0
    allowed, reason = tracker.allow_request(target)
    assert allowed is True
    assert reason == "half-open"
    allowed_second, reason_second = tracker.allow_request(target)
    assert allowed_second is False
    assert reason_second == "half-open-probe"

    # Failed probe reopens with an escalated cooldown.
    tracker.record_failure(target, attribution="deployment", failure_class="provider-unavailable")
    snap = tracker.snapshot()[target]
    assert snap["state"] == "open"
    assert snap["open_count"] == 2
    assert snap["cooldown_remaining_seconds"] == pytest.approx(20.0)

    # Successful probe closes the breaker and resets escalation.
    now[0] += 20.0
    allowed, reason = tracker.allow_request(target)
    assert allowed is True and reason == "half-open"
    tracker.record_success(target)
    snap = tracker.snapshot()[target]
    assert snap["state"] == "closed"
    assert snap["open_count"] == 0
    assert snap["consecutive_failures"] == 0


def test_consecutive_failures_open_even_below_rate_volume() -> None:
    tracker = HealthTracker(
        HealthPolicy(
            failure_rate_threshold=1.0,
            min_requests=100,
            consecutive_failure_threshold=3,
            cooldown_seconds=30.0,
        ),
        clock=lambda: 0.0,
    )
    for _ in range(2):
        tracker.record_failure("openai:gpt-4o", attribution="deployment")
    assert tracker.peek_state("openai:gpt-4o") == "closed"
    tracker.record_failure("openai:gpt-4o", attribution="deployment")
    assert tracker.peek_state("openai:gpt-4o") == "open"


def test_health_window_prunes_old_samples() -> None:
    now = [0.0]
    tracker = HealthTracker(
        HealthPolicy(
            failure_rate_threshold=0.5,
            min_requests=2,
            consecutive_failure_threshold=10,
            window_seconds=10.0,
            cooldown_seconds=10.0,
        ),
        clock=lambda: now[0],
    )
    tracker.record_failure("openai:gpt-4o", attribution="deployment")
    now[0] = 5.0
    tracker.record_failure("openai:gpt-4o", attribution="deployment")
    assert tracker.peek_state("openai:gpt-4o") == "open"
    tracker.reset()
    assert tracker.snapshot() == {}


def test_deployment_key_is_secret_free() -> None:
    assert deployment_key("opengateway.providers.openai", "gpt-4o") == "openai:gpt-4o"
    assert deployment_key("opengateway.providers.anthropic", None) == "anthropic"


def _patch_provider(monkeypatch: pytest.MonkeyPatch, module_name: str, attr: str, cls: Any) -> None:
    import importlib

    module = importlib.import_module(module_name)
    monkeypatch.setattr(module, attr, cls)


@pytest.mark.asyncio
async def test_open_primary_breaker_skips_primary_and_uses_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    calls = {"primary": 0, "fallback": 0}

    class _Primary(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["primary"] += 1
            return ChatResponse(id="x", model=request.model, content="x", usage={})

        async def close(self) -> None:
            return None

    class _Fallback(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["fallback"] += 1
            return ChatResponse(
                id="fb", model=request.model, content="fallback", usage={"total_tokens": 1}
            )

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", "OpenAIProvider", _Primary)
    _patch_provider(monkeypatch, "opengateway.providers.anthropic", "AnthropicProvider", _Fallback)
    tracker = get_health_tracker()
    tracker.reset()
    primary_key = "openai:gpt-4o"
    for _ in range(5):
        tracker.record_failure(primary_key, attribution="deployment")
    assert tracker.peek_state(primary_key) == "open"

    attempts: list[dict[str, Any]] = []
    _result, used = await chat_with_fallback(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        primary_module="opengateway.providers.openai",
        fallback_module="opengateway.providers.anthropic",
        attempts=attempts,
    )
    assert used == "opengateway.providers.anthropic"
    assert calls == {"primary": 0, "fallback": 1}
    assert [item["provider"] for item in attempts] == ["anthropic"]


@pytest.mark.asyncio
async def test_open_sole_target_remains_selectable_as_last_resort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    calls = {"count": 0}

    class _Primary(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["count"] += 1
            return ChatResponse(id="x", model=request.model, content="ok", usage={})

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", "OpenAIProvider", _Primary)
    tracker = get_health_tracker()
    tracker.reset()
    target_key = "openai:gpt-4o"
    for _ in range(5):
        tracker.record_failure(target_key, attribution="deployment")
    attempts: list[dict[str, Any]] = []
    _result, used = await chat_with_fallback(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        primary_module="opengateway.providers.openai",
        fallback_module=None,
        attempts=attempts,
    )
    assert used == "opengateway.providers.openai"
    assert calls["count"] == 1
    assert attempts[0]["health_state"] == "last-resort"
    assert tracker.peek_state(target_key) == "closed"


def test_success_records_health_and_closes_half_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")

    class _Ok(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(id="x", model=request.model, content="ok", usage={})

        async def close(self) -> None:
            return None

    _patch_provider(monkeypatch, "opengateway.providers.openai", "OpenAIProvider", _Ok)
    tracker = get_health_tracker()
    tracker.reset()
    result, _used = asyncio.run(
        chat_with_fallback(
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
        )
    )
    assert result["choices"][0]["message"]["content"] == "ok"
    snap = tracker.snapshot()["openai:gpt-4o"]
    assert snap["state"] == "closed"
    assert snap["successes"] == 1
