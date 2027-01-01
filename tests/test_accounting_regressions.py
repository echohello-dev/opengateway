"""Accounting/budget/streaming red-team regressions.

Covers streaming disconnect settlement on FastAPI/Mojo/dialect paths,
hidden-scope worst-case reservations, atomic multi-replica reservations,
TPM enforcement, live legacy-key auth, spend-ledger fail-closed/spooling,
and pre-stream quota cleanup.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import types
from types import SimpleNamespace
from typing import Any

import pytest

from opengateway.budgets import (
    LimitContext,
    SQLiteGovernanceStore,
    evaluate_request,
    flush_spend_spool,
    get_store,
    ledger_status,
    limits_for_key,
    now_iso,
    price_info_for,
    record_spend,
)
from opengateway.config import RouteRule, get_settings
from opengateway.errors import (
    BudgetExceededError,
    LimitsUnavailableError,
)
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.db import VirtualKeyRecord

ROOT_KEY = "sk-root-good"
TENANT_KEY = "sk-og-tenant"
TENANT_HASH = _hash_key(TENANT_KEY)
ROUTE_RULE = RouteRule(
    model="local-writer",
    primary="opengateway.providers.fake",
    input_price_per_1k=0.001,
    output_price_per_1k=0.002,
    max_output_tokens=1000,
)
ROUTES_JSON = json.dumps(
    [
        {
            "model": "local-writer",
            "primary": "opengateway.providers.fake",
            "input_price_per_1k": 0.001,
            "output_price_per_1k": 0.002,
            "max_output_tokens": 1000,
        }
    ]
)
BODY = {
    "model": "local-writer",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 20,
}


class _FakeKeyStore:
    def __init__(self, records: dict[str, Any]) -> None:
        self._records = records
        self.recorded: list[tuple[str, int]] = []

    def lookup(self, key_hash: str) -> Any:
        return self._records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        self.recorded.append((key_id, total_tokens))


def _record(**overrides: Any) -> VirtualKeyRecord:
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
        "workspace_id": "ws-1",
        "org_id": "org-1",
        "user_id": "user-1",
        "groups": ["team-a"],
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


def _install_key_store(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> _FakeKeyStore:
    store = _FakeKeyStore({TENANT_HASH: _record(**overrides)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    return store


def _setup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("ROUTES_JSON", ROUTES_JSON)
    get_settings.cache_clear()


def _install_provider(
    monkeypatch: pytest.MonkeyPatch, module_name: str, provider_cls: type
) -> None:
    module = types.ModuleType(module_name)
    module.FakeProvider = provider_cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)


def _ctx(**overrides: Any) -> LimitContext:
    values: dict[str, Any] = {
        "key_id": "vk_test",
        "person_id": "user-1",
        "workspace_id": "ws-1",
        "org_id": "org-1",
        "groups": ("team-a",),
        "model": "local-writer",
    }
    values.update(overrides)
    return LimitContext(**values)


def _drain_handle(handle: Any) -> list[str]:
    frames: list[str] = []
    for _ in range(200):
        code, payload = handle.next_chunk(1.0)
        if code == 2:
            return frames
        if payload:
            frames.append(payload)
    raise AssertionError("stream never reached EOF")


# ── H1: streaming disconnect / estimate settlement ─────────────────────────


async def test_fastapi_disconnect_settles_estimated_spend_and_releases_reservation() -> None:
    from opengateway.budgets import create_budget, spend_report
    from opengateway.main import _relay_chat_stream

    store = get_store()
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    ctx = _ctx()
    body = {
        "model": "local-writer",
        "messages": [{"role": "user", "content": "hello world"}],
        "max_tokens": 20,
    }
    evaluation = evaluate_request(ctx, "local-writer", body, route=ROUTE_RULE)
    assert evaluation.reservation_id is not None
    assert len(store.list_reservations()) == 1

    async def upstream() -> Any:
        yield json.dumps(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}],
            }
        )
        await asyncio.Event().wait()

    stream = upstream()
    first = await stream.__anext__()
    relay = _relay_chat_stream(
        stream,
        first,
        key_id="vk_test",
        model="local-writer",
        cancel=threading.Event(),
        on_mid_stream_error=lambda exc: None,
        route=ROUTE_RULE,
        budget_ctx=ctx,
        accepted_at=now_iso(),
        reservation_id=evaluation.reservation_id,
        request_body=body,
    )
    frame = await relay.__anext__()
    assert frame.startswith("data:")
    await relay.aclose()

    report = spend_report(key_id="vk_test", store=store)
    assert report["count"] == 1
    record = report["records"][0]
    assert record["total_tokens"] > 0
    assert record["cost_usd"] > 0
    assert record["metadata"]["estimated"] is True
    assert record["metadata"]["cancelled"] is True
    assert store.list_reservations() == []


def test_mojo_cancelled_stream_settles_estimated_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.budgets import create_budget, spend_report
    from opengateway.providers.base import BaseProvider, ChatResponse

    _setup_env(monkeypatch)
    _install_key_store(monkeypatch)
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    hold = threading.Event()

    class HoldingProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise AssertionError("unary not used")

        async def chat_stream(self, request: Any) -> Any:
            yield json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {"content": "partial"}, "finish_reason": None}
                    ],
                }
            )
            while not hold.is_set():
                await asyncio.sleep(0.01)

        async def close(self) -> None:
            return None

    _install_provider(monkeypatch, "opengateway.providers.fake", HoldingProvider)
    envelope = handle_chat_stream(
        body={**BODY, "stream": True},
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    handle = envelope["handle"]
    deadline = __import__("time").monotonic() + 2.0
    first = ""
    while __import__("time").monotonic() < deadline and not first:
        _code, payload = handle.next_chunk(0.2)
        first = str(payload or "")
    assert first
    handle.cancel()
    hold.set()
    _drain_handle(handle)

    store = get_store()
    report = spend_report(key_id="vk_test", store=store)
    assert report["count"] == 1
    record = report["records"][0]
    assert record["total_tokens"] > 0
    assert record["cost_usd"] > 0
    assert record["metadata"]["estimated"] is True
    assert record["metadata"]["cancelled"] is True
    assert store.list_reservations() == []


async def test_dialect_stream_disconnect_settles_estimated_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.budgets import create_budget, spend_report
    from opengateway.dialects.anthropic import (
        AnthropicStreamTranslator,
        parse_anthropic_request,
    )
    from opengateway.dialects.pipeline import dialect_stream_frames, open_dialect_stream
    from opengateway.providers.base import BaseProvider, ChatResponse
    from opengateway.traces import new_trace

    _setup_env(monkeypatch)
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")

    class StreamProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise AssertionError("unary not used")

        async def chat_stream(self, request: Any) -> Any:
            for piece in ("partial", " more"):
                yield json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                        ],
                    }
                )
            yield json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
                }
            )

        async def close(self) -> None:
            return None

    _install_provider(monkeypatch, "opengateway.providers.fake", StreamProvider)
    parsed = parse_anthropic_request(
        {
            "model": "local-writer",
            "max_tokens": 20,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        }
    )
    auth = SimpleNamespace(
        key_id="vk_test",
        models=None,
        max_budget=None,
        budget_used=0.0,
        max_cost_usd=None,
        tpm_limit=None,
        rpm_limit=None,
        workspace_id="ws-1",
        org_id="org-1",
        user_id="user-1",
        groups=["team-a"],
        role=None,
        is_admin=False,
        team_id=None,
    )
    from opengateway.dialects.pipeline import prepare_dialect_request

    prepared = prepare_dialect_request(parsed, auth)
    assert prepared.reservation_id is not None
    trace = new_trace(
        request_id="req-dialect-disconnect",
        headers={},
        key_id="vk_test",
        authorization=None,
        workspace="ws-1",
    )
    translator = AnthropicStreamTranslator(parsed)
    opened = await open_dialect_stream(prepared, trace)
    frames = dialect_stream_frames(prepared, translator, trace, opened=opened)
    seen = ""
    for _ in range(10):
        frame = await frames.__anext__()
        seen += frame
        if "partial" in frame:
            break
    assert "partial" in seen
    await frames.aclose()

    store = get_store()
    report = spend_report(key_id="vk_test", store=store)
    assert report["count"] == 1
    record = report["records"][0]
    assert record["total_tokens"] > 0
    assert record["cost_usd"] > 0
    assert record["metadata"]["estimated"] is True
    assert record["metadata"]["cancelled"] is True
    assert store.list_reservations() == []


# ── M3: hidden-scope worst-case, tools, selected route price, cap ───────────


def test_hidden_scope_worst_case_refuses_without_amounts_and_counts_tools() -> None:
    from opengateway.budgets import create_budget

    create_budget(scope="workspace", target="ws-1", limit_usd=0.001, window="month")
    body = {
        "model": "local-writer",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 20000,
    }
    ctx = _ctx()
    with pytest.raises(BudgetExceededError) as exc:
        evaluate_request(ctx, "local-writer", body, route=ROUTE_RULE)
    limit = exc.value.limit or {}
    assert limit["scope"] == "workspace"
    assert "limit_usd" not in limit
    assert "spent_usd" not in limit

    # Tools count toward the worst-case prompt estimate.
    tool_body = {
        "model": "local-writer",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "big_tool",
                    "description": "x" * 5000,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "max_tokens": 1,
    }
    with pytest.raises(BudgetExceededError):
        evaluate_request(ctx, "local-writer", tool_body, route=ROUTE_RULE)


def test_validate_output_token_cap() -> None:
    from opengateway.budgets import validate_output_token_cap
    from opengateway.errors import InvalidRequestError

    validate_output_token_cap({"max_tokens": 65536})
    with pytest.raises(InvalidRequestError):
        validate_output_token_cap({"max_tokens": 65537})
    with pytest.raises(InvalidRequestError):
        validate_output_token_cap({"max_completion_tokens": 100000})


def test_price_info_prefers_selected_route_over_cheapest_offer() -> None:
    offers = [
        SimpleNamespace(input_price_per_1k=0.001, output_price_per_1k=0.001, module="p_cheap"),
        SimpleNamespace(input_price_per_1k=0.01, output_price_per_1k=0.02, module="p_selected"),
    ]
    resolved = SimpleNamespace(offers=offers)
    info = price_info_for("local-writer", resolved=resolved, used_module="p_selected")
    assert info.known is True
    assert info.input_per_1k == 0.01


# ── M1: TPM enforcement ─────────────────────────────────────────────────────


class _TpmLimiter:
    def __init__(self, allow: bool) -> None:
        self._allow = allow
        self.token_calls: list[tuple[str, int, int]] = []

    def allow(self, key_id: str, rpm_limit: int) -> bool:
        return True

    def allow_tokens(self, key_id: str, tpm_limit: int, tokens: int) -> bool:
        self.token_calls.append((key_id, tpm_limit, tokens))
        return self._allow


def test_tpm_enforced_for_mojo_unary_and_streaming(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.providers.base import BaseProvider, ChatResponse

    _setup_env(monkeypatch)
    _install_key_store(monkeypatch, tpm_limit=1000)
    calls = {"chat": 0, "stream": 0}

    class CountingProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            calls["chat"] += 1
            return ChatResponse(id="x", model=request.model, content="ok", usage={})

        async def chat_stream(self, request: Any) -> Any:
            calls["stream"] += 1
            yield json.dumps({"choices": [{"delta": {"content": "ok"}}]})

        async def close(self) -> None:
            return None

    _install_provider(monkeypatch, "opengateway.providers.fake", CountingProvider)
    limiter = _TpmLimiter(allow=False)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)

    unary = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert unary["status"] == 429
    assert json.loads(unary["body"])["error"]["code"] == "rate_limited"
    assert dict(unary["headers"])["x-og-limit-kind"] == "tpm"

    stream = handle_chat_stream(
        body={**BODY, "stream": True},
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert stream["status"] == 429
    assert "handle" not in stream
    assert json.loads(stream["body"])["error"]["code"] == "rate_limited"
    assert calls == {"chat": 0, "stream": 0}
    assert len(limiter.token_calls) == 2
    assert all(
        call[0] == "vk_test" and call[1] == 1000 and call[2] > 0 for call in limiter.token_calls
    )


def test_tpm_enforced_for_fastapi_unary_and_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from opengateway.main import app
    from opengateway.providers.base import BaseProvider, ChatResponse

    _setup_env(monkeypatch)
    _install_key_store(monkeypatch, tpm_limit=1000)

    class CountingProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            raise AssertionError("provider must not be called")

        async def chat_stream(self, request: Any) -> Any:
            raise AssertionError("provider must not be called")
            yield ""

        async def close(self) -> None:
            return None

    _install_provider(monkeypatch, "opengateway.providers.fake", CountingProvider)
    limiter = _TpmLimiter(allow=False)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)
    headers = {"Authorization": f"Bearer {TENANT_KEY}"}
    with TestClient(app) as client:
        unary = client.post("/v1/chat/completions", json=BODY, headers=headers)
        assert unary.status_code == 429
        assert unary.json()["error"]["code"] == "rate_limited"
        assert unary.headers["x-og-limit-kind"] == "tpm"
        stream = client.post("/v1/chat/completions", json={**BODY, "stream": True}, headers=headers)
        assert stream.status_code == 429
        assert stream.json()["error"]["code"] == "rate_limited"
    assert len(limiter.token_calls) == 2


# ── M4: fail closed pre-dispatch, durable spool retry, status surfacing ─────


def test_ledger_unavailable_fails_closed_for_precheck_and_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.budgets import create_budget, get_store

    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    store = get_store()

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("ledger down")

    monkeypatch.setattr(store, "list_budgets", broken)
    with pytest.raises(LimitsUnavailableError):
        evaluate_request(_ctx(), "local-writer", BODY, route=ROUTE_RULE)
    with pytest.raises(LimitsUnavailableError):
        limits_for_key(_ctx())


def test_spend_ledger_spools_replays_and_surfaces_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.budgets import create_budget, get_store, spend_report

    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    store = get_store()
    ctx = _ctx()
    evaluation = evaluate_request(ctx, "local-writer", BODY, route=ROUTE_RULE)
    original_insert = store.insert_spend

    def failing_insert(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "insert_spend", failing_insert)
    record = record_spend(
        ctx,
        "local-writer",
        {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        route=ROUTE_RULE,
        reservation_id=evaluation.reservation_id,
    )
    assert record is None
    status = ledger_status()
    assert status["status"] == "degraded"
    assert status["pending_spooled"] == 1
    limits = limits_for_key(ctx)
    assert limits["ledger"]["status"] == "degraded"

    monkeypatch.setattr(store, "insert_spend", original_insert)
    replayed = flush_spend_spool(store)
    assert replayed == 1
    report = spend_report(key_id="vk_test", store=store)
    assert report["count"] == 1
    assert report["total_tokens"] == 5
    assert store.list_reservations() == []
    assert ledger_status()["status"] == "ok"
    assert ledger_status()["pending_spooled"] == 0
    assert flush_spend_spool(store) == 0


# ── Atomic multi-replica reservations ───────────────────────────────────────


def test_atomic_reservation_prevents_oversubscription_across_replicas(
    tmp_path: Any,
) -> None:
    path = tmp_path / "reservations.sqlite3"
    store_a = SQLiteGovernanceStore(str(path))
    store_b = SQLiteGovernanceStore(str(path))
    try:
        from opengateway.budgets import create_budget, release_reservation

        body = {**BODY, "max_tokens": 100}
        estimate = 0.1  # 100 output tokens at $1/1k plus a small prompt
        rule = RouteRule(
            model="local-writer",
            primary="opengateway.providers.fake",
            input_price_per_1k=0.0,
            output_price_per_1k=1.0,
            max_output_tokens=100,
        )
        create_budget(
            scope="key",
            target="vk_test",
            limit_usd=0.15,
            window="month",
            store=store_a,
        )
        barrier = threading.Barrier(2)
        results: list[Any] = []
        errors: list[BaseException] = []

        def attempt(store: SQLiteGovernanceStore) -> None:
            barrier.wait()
            try:
                results.append(
                    evaluate_request(
                        _ctx(),
                        "local-writer",
                        body,
                        route=rule,
                        store=store,
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)

        threads = [
            threading.Thread(target=attempt, args=(store_a,)),
            threading.Thread(target=attempt, args=(store_b,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(results) == 1, (results, errors, estimate)
        assert len(errors) == 1
        assert isinstance(errors[0], BudgetExceededError)
        assert len(store_a.list_reservations()) == 1
        reservation_id = results[0].reservation_id
        assert reservation_id is not None
        release_reservation(reservation_id, store=store_a)
        assert store_b.list_reservations() == []
        # After release the other replica can admit the next request.
        second = evaluate_request(_ctx(), "local-writer", body, route=rule, store=store_b)
        assert second.reservation_id is not None
    finally:
        store_a.close()
        store_b.close()


# ── Pre-stream quota cleanup ────────────────────────────────────────────────


async def test_pre_stream_unexpected_exception_releases_lease_and_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.budgets import acquire_concurrency, create_budget, get_store
    from opengateway.dialects.anthropic import parse_anthropic_request
    from opengateway.dialects.pipeline import open_dialect_stream, prepare_dialect_request
    from opengateway.providers.base import BaseProvider
    from opengateway.traces import new_trace

    _setup_env(monkeypatch)
    monkeypatch.setenv("BUDGET_KEY_CONCURRENCY", "1")
    get_settings.cache_clear()
    budget = create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")

    class BrokenInitProvider(BaseProvider):
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            raise ValueError("boom")

        async def chat(self, request: Any) -> Any:
            raise AssertionError("not called")

        async def chat_stream(self, request: Any) -> Any:
            if False:  # pragma: no cover
                yield ""
            return

        async def close(self) -> None:
            return None

    _install_provider(monkeypatch, "opengateway.providers.fake", BrokenInitProvider)
    parsed = parse_anthropic_request(
        {
            "model": "local-writer",
            "max_tokens": 20,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    auth = SimpleNamespace(
        key_id="vk_test",
        models=None,
        max_budget=None,
        budget_used=0.0,
        max_cost_usd=None,
        tpm_limit=None,
        rpm_limit=None,
        workspace_id="ws-1",
        org_id="org-1",
        user_id="user-1",
        groups=["team-a"],
        role=None,
        is_admin=False,
        team_id=None,
    )
    prepared = prepare_dialect_request(parsed, auth)
    trace = new_trace(
        request_id="req-pre-stream-error",
        headers={},
        key_id="vk_test",
        authorization=None,
        workspace="ws-1",
    )
    with pytest.raises(ValueError):
        await open_dialect_stream(prepared, trace)

    store = get_store()
    assert store.list_reservations() == []
    lease = acquire_concurrency(_ctx(), (budget,))
    assert lease is not None
    lease.release()
