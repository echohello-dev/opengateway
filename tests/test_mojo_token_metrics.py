"""Mojo bridge token totals appended to the Prometheus scrape (issue #91)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families

from opengateway.mojo_bridge import handle_chat, handle_chat_stream, render_token_metrics
from opengateway.mojo_bridge.token_metrics import observe_bridge_tokens, reset_token_metrics
from tests.test_mojo_bridge import _drain_stream, _register_fake_provider

SampleKey = tuple[str, tuple[tuple[str, str], ...]]

_CHAT = {"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]}
_USAGE_12 = {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}


@pytest.fixture(autouse=True)
def _reset_bridge_tokens() -> Iterator[None]:
    from opengateway.config import get_settings
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache

    reset_token_metrics()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    yield
    reset_token_metrics()
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()


def _samples(text: str) -> dict[SampleKey, float]:
    found: dict[SampleKey, float] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            labels = tuple(sorted(sample.labels.items()))
            found[(sample.name, labels)] = sample.value
    return found


def _value(samples: dict[SampleKey, float], name: str, **labels: str) -> float:
    key = (name, tuple(sorted(labels.items())))
    return samples.get(key, 0.0)


def _token_total(model: str = "gpt-4") -> float:
    return _value(_samples(render_token_metrics()), "opengateway_tokens_total", model=model)


def _root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")


def test_render_exposes_the_series_before_any_chat() -> None:
    text = render_token_metrics()
    assert text.startswith("# HELP opengateway_tokens_total ")
    assert "# TYPE opengateway_tokens_total counter\n" in text
    assert _samples(text) == {}


def test_successful_chat_counts_tokens_by_model(monkeypatch: pytest.MonkeyPatch) -> None:
    _root_env(monkeypatch)
    _register_fake_provider(["ok"], usage=_USAGE_12)

    envelope = handle_chat(
        body=_CHAT,
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    assert _token_total() == 12.0


def test_second_model_is_a_separate_series(monkeypatch: pytest.MonkeyPatch) -> None:
    _root_env(monkeypatch)
    _register_fake_provider(["ok"], usage=_USAGE_12)

    first = handle_chat(
        body=_CHAT,
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )
    second = handle_chat(
        body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert first["status"] == 200
    assert second["status"] == 200
    assert _token_total("gpt-4") == 12.0
    assert _token_total("gpt-4o") == 12.0


def test_zero_usage_and_rejected_chat_add_no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    _root_env(monkeypatch)
    _register_fake_provider(
        ["ok"], usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    )

    counted = handle_chat(
        body=_CHAT,
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )
    rejected = handle_chat(
        body=_CHAT,
        authorization=None,
        provider_module="opengateway.providers.fake",
    )

    assert counted["status"] == 200
    assert rejected["status"] == 401
    assert _token_total() == 0.0


def test_missing_provider_key_adds_no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")

    envelope = handle_chat(
        body=_CHAT,
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.openai",
    )

    assert envelope["status"] == 503
    assert _token_total() == 0.0


def test_stream_counts_tokens_from_the_usage_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    _root_env(monkeypatch)
    _register_fake_provider(
        ["Hello"], usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    )

    envelope = handle_chat_stream(
        body={**_CHAT, "stream": True},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    assert frames[-1] == "data: [DONE]\n\n"
    assert _token_total() == 7.0


def test_stream_without_usage_estimates_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    _root_env(monkeypatch)
    _register_fake_provider(["Hello"], usage=None)

    envelope = handle_chat_stream(
        body={**_CHAT, "stream": True},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    _drain_stream(envelope["handle"])
    assert _token_total() > 0.0


def test_cancelled_stream_settles_observed_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client cancel after a usage frame still settles the observed total."""
    _root_env(monkeypatch)
    hold = threading.Event()
    _install_holding_provider(hold)

    envelope = handle_chat_stream(
        body={**_CHAT, "stream": True},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    handle = envelope["handle"]
    frame = _next_frame(handle)
    assert frame is not None and "usage" in frame
    handle.cancel()
    hold.set()
    assert _drain_stream(handle) is not None
    assert _token_total() == 9.0


def test_label_values_are_escaped() -> None:
    observe_bridge_tokens('say "hi"\\\n', 4)

    samples = _samples(render_token_metrics())

    assert _value(samples, "opengateway_tokens_total", model='say "hi"\\\n') == 4.0


def _next_frame(handle: Any, timeout_s: float = 2.0) -> str | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        code, payload = handle.next_chunk(0.2)
        if code == 2:
            return None
        if payload:
            return str(payload)
    raise AssertionError("stream produced no frame")


def _install_holding_provider(hold: threading.Event) -> None:
    import sys
    import types

    from opengateway.providers.base import BaseProvider

    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> Any:
            raise AssertionError("unary chat is not used")

        async def chat_stream(self, request: Any) -> Any:
            yield json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "model": request.model,
                    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 7, "total_tokens": 9},
                }
            )
            while not hold.is_set():
                await asyncio.sleep(0.01)

        async def close(self) -> None:
            return None

    module = types.ModuleType("opengateway.providers.fake")
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    sys.modules["opengateway.providers.fake"] = module


def test_disabled_metrics_skips_bridge_token_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.config import get_settings

    monkeypatch.setenv("ENABLE_METRICS", "false")
    get_settings.cache_clear()
    observe_bridge_tokens("gpt-4", 12)
    assert _token_total() == 0.0
