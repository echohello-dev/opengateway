"""Multi-scope budgets, windows, limits endpoint, headers and concurrency (#135)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.budgets import (
    Budget,
    LimitContext,
    SpendRecord,
    acquire_concurrency,
    create_budget,
    evaluate_request,
    get_store,
    limits_for_key,
    now_iso,
    price_info_for,
    reprice_unknown_spend,
    reset_concurrency_state,
    spend_report,
    utc_window,
)
from opengateway.config import get_settings
from opengateway.errors import PriceUnavailableError, RateLimitedError
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat
from opengateway.mojo_bridge.auth import _hash_key

ROOT_KEY = "sk-root-good"
TENANT_KEY = "sk-og-tenant"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
TENANT = {"Authorization": f"Bearer {TENANT_KEY}"}

ROUTES = [
    {
        "model": "local-writer",
        "primary": "opengateway.providers.fake",
        "input_price_per_1k": 0.001,
        "output_price_per_1k": 0.002,
        "max_output_tokens": 16384,
    }
]

BODY = {
    "model": "local-writer",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 100,
}


@pytest.fixture(autouse=True)
def _reset() -> Any:
    from opengateway.mojo_bridge import auth as bridge_auth

    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_concurrency_state()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_concurrency_state()


class _FakeStore:
    def __init__(self, records: dict[str, Any]) -> None:
        self.records = records

    def lookup(self, key_hash: str) -> Any:
        return self.records.get(key_hash)

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        pass


def _record(**overrides: Any) -> Any:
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
        "workspace_id": "ws-1",
        "org_id": "org-1",
        "user_id": "user-1",
        "groups": ["team-a"],
    }
    defaults.update(overrides)
    return VirtualKeyRecord(**defaults)


def _setup(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> _FakeStore:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("ROUTES_JSON", json.dumps(ROUTES))
    get_settings.cache_clear()
    store = _FakeStore({_hash_key(TENANT_KEY): _record(**overrides)})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    return store


def _register_provider(chunks: list[str] | None = None) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    _register_fake_provider(
        chunks or ["ok"],
        usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    )


def _insert_spend(
    *,
    key_id: str = "vk_test",
    person_id: str = "user-1",
    model: str = "local-writer",
    workspace_id: str | None = "ws-1",
    org_id: str | None = "org-1",
    groups: tuple[str, ...] = ("team-a",),
    cost: float,
    occurred_at: str | None = None,
) -> None:
    timestamp = occurred_at or now_iso()
    get_store().insert_spend(
        SpendRecord(
            id=f"spend_test_{cost}_{occurred_at}",
            occurred_at=timestamp,
            accepted_at=timestamp,
            key_id=key_id,
            person_id=person_id,
            model=model,
            workspace_id=workspace_id,
            org_id=org_id,
            groups=groups,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=cost,
            priced=True,
        )
    )


# ── Windows ─────────────────────────────────────────────────────────────────


def test_utc_windows_day_week_month_and_total_resets() -> None:
    moment = datetime(2026, 12, 30, 15, 45, tzinfo=UTC)  # Wednesday
    day = utc_window("day", moment)
    assert day[0] == datetime(2026, 12, 30, tzinfo=UTC)
    assert day[1] == datetime(2026, 12, 31, tzinfo=UTC)
    assert day[2] == "day:2026-12-30"
    assert day[3] == "2026-12-31T00:00:00.000000Z"

    week = utc_window("week", moment)
    assert week[0] == datetime(2026, 12, 28, tzinfo=UTC)  # Monday
    assert week[1] == datetime(2027, 1, 4, tzinfo=UTC)
    assert week[2] == "week:2026-W53"
    assert week[3] == "2027-01-04T00:00:00.000000Z"

    month = utc_window("month", moment)
    assert month[0] == datetime(2026, 12, 1, tzinfo=UTC)
    assert month[1] == datetime(2027, 1, 1, tzinfo=UTC)
    assert month[2] == "month:2026-12"
    assert month[3] == "2027-01-01T00:00:00.000000Z"

    created = "2026-12-20T10:00:00.000000Z"
    total = utc_window("total", moment, created)
    assert total[0] == datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert total[1] is None
    assert total[2] == "total"
    assert total[3] is None


# ── Scopes and applicability ────────────────────────────────────────────────


def test_budget_scopes_defaults_and_qualifiers_apply_correctly() -> None:
    ctx = LimitContext(
        key_id="vk_test",
        person_id="user-1",
        workspace_id="ws-1",
        org_id="org-1",
        groups=("team-a",),
        model="local-writer",
    )
    key_budget = Budget("k", "key", "vk_test", "month", 10.0)
    key_default_other_ws = Budget("kd", "key", "*", "month", 10.0, workspace_id="ws-2")
    key_default_same_ws = Budget("kd2", "key", "*", "month", 10.0, workspace_id="ws-1")
    person_budget = Budget("p", "person", "user-1", "week", 10.0, workspace_id="ws-1")
    person_other_ws = Budget("p2", "person", "user-1", "week", 10.0, workspace_id="ws-2")
    model_budget = Budget("m", "model", "local-writer", "day", 10.0)
    model_other = Budget("m2", "model", "gpt-4o-mini", "day", 10.0)
    workspace_budget = Budget("w", "workspace", "ws-1", "month", 10.0)
    org_budget = Budget("o", "organisation", "org-1", "month", 10.0)
    group_budget = Budget("g", "group", "team-a", "month", 10.0)
    group_default = Budget("gd", "group", "*", "month", 10.0)

    from opengateway.budgets import budget_applies

    assert budget_applies(key_budget, ctx, "local-writer")
    assert not budget_applies(key_default_other_ws, ctx, "local-writer")
    assert budget_applies(key_default_same_ws, ctx, "local-writer")
    assert budget_applies(person_budget, ctx, "local-writer")
    assert not budget_applies(person_other_ws, ctx, "local-writer")
    assert budget_applies(model_budget, ctx, "local-writer")
    assert not budget_applies(model_other, ctx, "local-writer")
    assert budget_applies(workspace_budget, ctx, "local-writer")
    assert budget_applies(org_budget, ctx, "local-writer")
    assert budget_applies(group_budget, ctx, "local-writer")
    assert budget_applies(group_default, ctx, "local-writer")


def test_budget_scope_aliases_and_validation() -> None:
    budget = create_budget(
        scope="organization",
        target="org-9",
        limit_usd=5,
        window="day",
        on_limit="alert",
    )
    assert budget.scope == "organisation"
    assert budget.on_limit == "alert"
    assert budget.thresholds == (50.0, 80.0, 100.0)

    with pytest.raises(Exception) as exc:
        create_budget(scope="bogus", limit_usd=1)
    assert getattr(exc.value, "code", None) == "invalid_request"

    with pytest.raises(Exception) as exc:
        create_budget(scope="workspace", target=None, limit_usd=1)
    assert getattr(exc.value, "code", None) == "invalid_request"


# ── Modes, refusal contract, headers ────────────────────────────────────────


def test_alert_only_budget_never_refuses_or_sets_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    _register_provider(["ok"])
    create_budget(
        scope="key",
        target="vk_test",
        limit_usd=1.0,
        window="month",
        on_limit="alert",
    )
    _insert_spend(cost=10.0)

    envelope = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    headers = dict(envelope["headers"])
    assert "x-og-budget-scope" not in headers
    assert "x-og-budget-remaining-usd" not in headers


def test_hidden_workspace_budget_refusal_omits_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    create_budget(scope="workspace", target="ws-1", limit_usd=5.0, window="month")
    _insert_spend(cost=5.0)

    envelope = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 402
    error = json.loads(envelope["body"])["error"]
    assert error["code"] == "budget_exceeded"
    assert dict(envelope["headers"])["x-should-retry"] == "false"
    assert error["limit"]["scope"] == "workspace"
    assert error["limit"]["window"] == "month"
    assert error["limit"]["resets_at"]
    assert "limit_usd" not in error["limit"]
    assert "spent_usd" not in error["limit"]
    assert "5.0" not in envelope["body"]
    assert "x-og-budget-scope" not in dict(envelope["headers"])


@pytest.mark.parametrize("scope", ["organisation", "model", "workspace"])
def test_hidden_org_model_workspace_amounts_never_leak(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    _setup(monkeypatch)
    target = {"organisation": "org-1", "model": "local-writer", "workspace": "ws-1"}[scope]
    create_budget(scope=scope, target=target, limit_usd=2.0, window="month")
    _insert_spend(cost=2.0)
    envelope = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 402
    error = json.loads(envelope["body"])["error"]
    assert "limit_usd" not in error["limit"]
    assert "spent_usd" not in error["limit"]
    assert "2.0" not in envelope["body"]


def test_visible_key_budget_refusal_has_amounts_and_resets_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    create_budget(scope="key", target="vk_test", limit_usd=5.0, window="month")
    _insert_spend(cost=5.0)

    envelope = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 402
    error = json.loads(envelope["body"])["error"]
    assert error["limit"] == {
        "scope": "key",
        "window": "month",
        "resets_at": error["limit"]["resets_at"],
        "limit_usd": 5.0,
        "spent_usd": 5.0,
    }


def test_worst_case_visible_budget_refuses_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    create_budget(scope="person", target="user-1", limit_usd=0.01, window="month")
    # No spend; huge max_tokens estimate at cheapest price exceeds remaining.
    body = {**BODY, "max_tokens": 20000}
    envelope = handle_chat(
        body=body,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 402
    error = json.loads(envelope["body"])["error"]
    assert error["limit"]["scope"] == "person"
    assert error["limit"]["limit_usd"] == 0.01


def test_success_headers_expose_tightest_visible_personal_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    _register_provider(["ok"])
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    create_budget(scope="person", target="user-1", limit_usd=5.0, window="month")
    create_budget(scope="workspace", target="ws-1", limit_usd=1000.0, window="month")
    create_budget(
        scope="model",
        target="local-writer",
        limit_usd=1000.0,
        window="month",
        on_limit="alert",
    )
    _insert_spend(cost=3.0)  # key remaining 7, person remaining 2 => person tightest

    envelope = handle_chat(
        body=BODY,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 200
    headers = dict(envelope["headers"])
    assert headers["x-og-budget-scope"] == "person"
    assert headers["x-og-budget-window"] == "month"
    assert float(headers["x-og-budget-limit-usd"]) == 5.0
    assert float(headers["x-og-budget-remaining-usd"]) == 2.0
    assert headers["x-og-budget-reset"].startswith("20")
    assert "x-og-budget-remaining-usd" not in {key for key in headers if "model" in key}


def test_legacy_max_cost_usd_compatibility_and_limits_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch, max_cost_usd=0.01, max_budget=100.0, budget_used=25.0, rpm_limit=60)
    _register_provider(["ok"])
    envelope = handle_chat(
        body={**BODY, "max_tokens": 20000},
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert envelope["status"] == 402
    assert "cost budget exceeded" in envelope["body"]
    assert "max_cost_usd" in envelope["body"]

    limits = limits_for_key(
        LimitContext.from_auth(
            _record(max_cost_usd=0.01, max_budget=100.0, budget_used=25.0, rpm_limit=60)
        )
    )
    assert any(item["legacy"] and item["limit_usd"] == 0.01 for item in limits["budgets"])
    assert any(item.get("limit_tokens") == 100.0 for item in limits["budgets"])
    assert any(item["kind"] == "rpm" and item["limit"] == 60 for item in limits["rate_limits"])


# ── Unknown prices and retroactive pricing ──────────────────────────────────


def test_unknown_price_refused_then_allowed_and_repriced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-unpriced", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()
    store = _FakeStore({_hash_key(TENANT_KEY): _record()})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    _register_provider(["ok"])
    budget = create_budget(scope="key", target="vk_test", limit_usd=5.0, window="month")
    body = {
        "model": "local-unpriced",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    }

    denied = handle_chat(
        body=body,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert denied["status"] == 403
    error = json.loads(denied["body"])["error"]
    assert error["code"] == "price_unavailable"
    assert dict(denied["headers"])["x-should-retry"] == "false"

    from opengateway.budgets import update_budget

    update_budget(budget.id, unknown_price="allow")
    allowed = handle_chat(
        body=body,
        authorization=f"Bearer {TENANT_KEY}",
        provider_module="opengateway.providers.fake",
    )
    assert allowed["status"] == 200
    report = spend_report(key_id="vk_test")
    assert report["records"][0]["priced"] is False
    original_occurred = report["records"][0]["occurred_at"]

    updated = reprice_unknown_spend("local-unpriced", 0.001, 0.002)
    assert updated == 1
    repriced = spend_report(key_id="vk_test")["records"][0]
    assert repriced["priced"] is True
    assert repriced["cost_usd"] > 0
    assert repriced["occurred_at"] == original_occurred


def test_price_info_unknown_for_zero_priced_route() -> None:
    from opengateway.config import RouteRule

    rule = RouteRule(model="x", primary="fake")
    info = price_info_for("x", route=rule)
    assert info.known is False


# ── Limits endpoint and admin endpoints ─────────────────────────────────────


def test_limits_endpoint_lists_applicable_budgets_and_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch, rpm_limit=60, tpm_limit=1000, max_budget=500.0, budget_used=10.0)
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    create_budget(scope="workspace", target="ws-1", limit_usd=100.0, window="month")
    create_budget(scope="model", target="local-writer", limit_usd=50.0, window="day")
    create_budget(scope="organisation", target="org-1", limit_usd=500.0, window="month")
    _insert_spend(cost=2.5)

    with TestClient(app) as client:
        response = client.get("/v1/limits", headers=TENANT)
    assert response.status_code == 200
    body = response.json()
    assert body["key_id"] == "vk_test"
    assert body["rpm_limit"] == 60
    assert body["tpm_limit"] == 1000
    by_scope = {item["scope"]: item for item in body["budgets"] if not item.get("legacy")}
    assert set(by_scope) == {"key", "workspace", "model", "organisation"}
    assert by_scope["key"]["limit_usd"] == 10.0
    assert by_scope["key"]["spent_usd"] == 2.5
    assert "limit_usd" not in by_scope["workspace"]
    assert "spent_usd" not in by_scope["workspace"]
    assert "limit_usd" not in by_scope["model"]
    assert "limit_usd" not in by_scope["organisation"]
    kinds = {item["kind"] for item in body["rate_limits"]}
    assert {"rpm", "tpm", "concurrency"} <= kinds
    assert any(item.get("limit_tokens") == 500.0 for item in body["budgets"])


def test_admin_budget_crud_and_invalid_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    with TestClient(app) as client:
        created = client.post(
            "/admin/v1/budgets",
            headers=ROOT,
            json={
                "scope": "key",
                "target": "vk_test",
                "limit_usd": 25,
                "window": "week",
                "mode": "refuse",
                "scope_id": "vk_test",
            },
        )
        assert created.status_code == 201
        budget = created.json()["budget"]
        assert budget["scope"] == "key"
        assert budget["window"] == "week"
        budget_id = budget["id"]

        listed = client.get("/admin/v1/budgets", headers=ROOT)
        assert listed.status_code == 200
        assert listed.json()["count"] == 1

        patched = client.patch(
            f"/admin/v1/budgets/{budget_id}",
            headers=ROOT,
            json={"limit_usd": 50, "on_limit": "alert"},
        )
        assert patched.status_code == 200
        assert patched.json()["budget"]["limit_usd"] == 50.0
        assert patched.json()["budget"]["mode"] == "alert"

        bad = client.post(
            "/admin/v1/budgets",
            headers=ROOT,
            json={"scope": "nope", "limit_usd": 1},
        )
        assert bad.status_code == 400

        deleted = client.delete(f"/admin/v1/budgets/{budget_id}", headers=ROOT)
        assert deleted.status_code == 200
        assert client.get(f"/admin/v1/budgets/{budget_id}", headers=ROOT).status_code == 404


def test_spend_report_and_reprice_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    store = get_store()
    store.insert_spend(
        SpendRecord(
            id="spend_unpriced",
            occurred_at=now_iso(),
            accepted_at=now_iso(),
            key_id="vk_test",
            person_id="user-1",
            model="local-unpriced",
            workspace_id="ws-1",
            org_id="org-1",
            groups=(),
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
            cost_usd=0.0,
            priced=False,
        )
    )
    with TestClient(app) as client:
        report = client.get("/admin/v1/spend", headers=ROOT)
        assert report.status_code == 200
        assert report.json()["unpriced_count"] == 1
        repriced = client.post(
            "/admin/v1/spend/reprice",
            headers=ROOT,
            json={
                "model": "local-unpriced",
                "input_price_per_1k": 0.001,
                "output_price_per_1k": 0.002,
            },
        )
        assert repriced.status_code == 200
        assert repriced.json()["updated"] == 1
    final = spend_report(model="local-unpriced")
    assert final["total_cost_usd"] > 0
    assert final["unpriced_count"] == 0


# ── Concurrency caps ────────────────────────────────────────────────────────


def test_concurrency_caps_per_key_and_other_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUDGET_KEY_CONCURRENCY", "2")
    monkeypatch.setenv("BUDGET_SCOPE_CONCURRENCY", "5")
    get_settings.cache_clear()
    budget = create_budget(scope="workspace", target="ws-1", limit_usd=100, window="month")
    ctx = LimitContext(
        key_id="vk_test",
        person_id="user-1",
        workspace_id="ws-1",
        org_id="org-1",
        model="local-writer",
    )
    lease1 = acquire_concurrency(ctx, [budget])
    lease2 = acquire_concurrency(ctx, [budget])
    assert lease1 is not None and lease2 is not None
    with pytest.raises(RateLimitedError) as exc:
        acquire_concurrency(ctx, [budget])
    error = exc.value
    assert error.status == 429
    assert error.retry_after_s == 1.0
    assert error.limit == {"scope": "key", "window": "concurrency"}
    assert error.extra_headers["x-og-limit-scope"] == "key"
    lease1.release()
    lease3 = acquire_concurrency(ctx, [budget])
    assert lease3 is not None
    lease2.release()
    lease3.release()
    reset_concurrency_state()

    # Workspace cap of 1 applies once the key cap allows.
    monkeypatch.setenv("BUDGET_KEY_CONCURRENCY", "10")
    monkeypatch.setenv("BUDGET_SCOPE_CONCURRENCY", "1")
    get_settings.cache_clear()
    first = acquire_concurrency(ctx, [budget])
    assert first is not None
    with pytest.raises(RateLimitedError) as scope_exc:
        acquire_concurrency(ctx, [budget])
    assert scope_exc.value.extra_headers["x-og-limit-scope"] == "workspace"
    first.release()


def test_concurrency_429_contract_via_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUDGET_KEY_CONCURRENCY", "1")
    _setup(monkeypatch)
    create_budget(scope="key", target="vk_test", limit_usd=100, window="month")
    ctx = LimitContext(key_id="vk_test", person_id="user-1", workspace_id="ws-1")
    lease = acquire_concurrency(ctx, [Budget("k", "key", "vk_test", "month", 100.0)])
    assert lease is not None
    try:
        envelope = handle_chat(
            body=BODY,
            authorization=f"Bearer {TENANT_KEY}",
            provider_module="opengateway.providers.fake",
        )
    finally:
        lease.release()
    assert envelope["status"] == 429
    assert dict(envelope["headers"])["retry-after"] == "1"
    error = json.loads(envelope["body"])["error"]
    assert error["code"] == "rate_limited"
    assert error["limit"] == {"scope": "key", "window": "concurrency"}


# ── Spent ledger semantics ──────────────────────────────────────────────────


def test_total_window_counts_from_creation_and_day_window_has_utc_boundary() -> None:
    created = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    budget = create_budget(
        scope="key",
        target="vk_test",
        limit_usd=10.0,
        window="total",
        now=created,
    )
    before = SpendRecord(
        id="before",
        occurred_at="2026-12-30T11:00:00.000000Z",
        accepted_at="2026-12-30T11:00:00.000000Z",
        key_id="vk_test",
        person_id=None,
        model="m",
        workspace_id=None,
        org_id=None,
        groups=(),
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost_usd=4.0,
        priced=True,
    )
    after = SpendRecord(
        id="after",
        occurred_at="2026-12-30T13:00:00.000000Z",
        accepted_at="2026-12-30T13:00:00.000000Z",
        key_id="vk_test",
        person_id=None,
        model="m",
        workspace_id=None,
        org_id=None,
        groups=(),
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost_usd=3.0,
        priced=True,
    )
    get_store().insert_spend(before)
    get_store().insert_spend(after)
    from opengateway.budgets import compute_status

    total = compute_status(budget, now=created)
    assert total.spent_usd == 3.0

    day_budget = create_budget(
        scope="key",
        target="vk_test",
        limit_usd=10.0,
        window="day",
        now=created,
    )
    day = compute_status(day_budget, now=datetime(2026, 12, 31, 1, 0, tzinfo=UTC))
    assert day.spent_usd == 0.0
    assert day.resets_at == "2027-01-01T00:00:00.000000Z"


def test_evaluate_request_raises_price_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    create_budget(scope="key", target="vk_test", limit_usd=5.0, window="month")
    ctx = LimitContext(key_id="vk_test", person_id="user-1")
    with pytest.raises(PriceUnavailableError):
        evaluate_request(ctx, "unknown-price-model", BODY)


def test_fastapi_budget_headers_and_stream_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _setup(monkeypatch)
    _register_provider(["ok"])
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=BODY, headers=TENANT)
        assert response.status_code == 200
        assert response.headers["x-og-budget-scope"] == "key"
        assert float(response.headers["x-og-budget-limit-usd"]) == 10.0

        stream = client.post(
            "/v1/chat/completions",
            json={**BODY, "stream": True},
            headers=TENANT,
        )
        assert stream.status_code == 200
        assert stream.headers["x-og-budget-scope"] == "key"
        assert stream.text.rstrip().endswith("data: [DONE]")
    report = spend_report(key_id="vk_test")
    assert report["count"] == 2
    assert report["total_cost_usd"] > 0


def test_control_plane_key_and_workspace_scoped_admin_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    with TestClient(app) as client:
        ws_resp = client.post(
            "/admin/v1/workspaces",
            headers=ROOT,
            json={"slug": "budget-team", "name": "Budget Team"},
        )
        assert ws_resp.status_code == 201, ws_resp.text
        ws_id = ws_resp.json()["workspace"]["id"]
        other = client.post(
            "/admin/v1/workspaces",
            headers=ROOT,
            json={"slug": "other-team", "name": "Other Team"},
        )
        other_ws = other.json()["workspace"]["id"]

        user_resp = client.post(
            "/admin/v1/users",
            headers=ROOT,
            json={"email": "budget-dev@example.com", "name": "Budget Dev"},
        )
        assert user_resp.status_code == 201
        user_id = user_resp.json()["user"]["id"]
        role_resp = client.post(
            f"/admin/v1/users/{user_id}/roles",
            headers=ROOT,
            json={"role": "developer", "workspace_id": ws_id},
        )
        assert role_resp.status_code == 201, role_resp.text
        key_resp = client.post(
            f"/admin/v1/workspaces/{ws_id}/keys",
            headers=ROOT,
            json={"name": "personal", "kind": "personal", "owner_user_id": user_id},
        )
        assert key_resp.status_code == 201, key_resp.text
        key_id = key_resp.json()["key"]["id"]
        key_headers = {"Authorization": f"Bearer {key_resp.json()['key']['secret']}"}

        ws_budget = client.post(
            "/admin/v1/budgets",
            headers=ROOT,
            json={
                "scope": "workspace",
                "target": ws_id,
                "limit_usd": 100,
                "window": "month",
            },
        )
        assert ws_budget.status_code == 201
        key_budget = client.post(
            "/admin/v1/budgets",
            headers=ROOT,
            json={
                "scope": "key",
                "target": key_id,
                "limit_usd": 10,
                "window": "month",
                "workspace_id": ws_id,
            },
        )
        assert key_budget.status_code == 201
        other_budget = client.post(
            "/admin/v1/budgets",
            headers=ROOT,
            json={
                "scope": "workspace",
                "target": other_ws,
                "limit_usd": 50,
                "window": "month",
            },
        )
        assert other_budget.status_code == 201

        limits = client.get("/v1/limits", headers=key_headers)
        assert limits.status_code == 200
        body = limits.json()
        assert body["key_id"] == key_id
        by_scope = {item["scope"]: item for item in body["budgets"]}
        assert set(by_scope) == {"key", "workspace"}
        assert by_scope["key"]["limit_usd"] == 10.0
        assert "limit_usd" not in by_scope["workspace"]

        session = client.post("/admin/v1/sessions", json={}, headers=ROOT)
        session_headers = {"Authorization": f"Bearer {session.json()['session_token']}"}
        admin_key_resp = client.post(
            "/admin/v1/admin-keys",
            headers=session_headers,
            json={
                "name": "ws-budget-admin",
                "preset": "workspace-admin",
                "workspace_id": ws_id,
            },
        )
        assert admin_key_resp.status_code == 201, admin_key_resp.text
        ws_admin_headers = {
            "Authorization": f"Bearer {admin_key_resp.json()['admin_key']['secret']}"
        }
        scoped_list = client.get("/admin/v1/budgets", headers=ws_admin_headers)
        assert scoped_list.status_code == 200
        listed = scoped_list.json()["budgets"]
        assert any(item["id"] == ws_budget.json()["budget"]["id"] for item in listed)
        assert any(item["id"] == key_budget.json()["budget"]["id"] for item in listed)
        assert all(item["id"] != other_budget.json()["budget"]["id"] for item in listed)

        # A workspace-scoped admin credential is clamped to its own workspace.
        clamped = client.post(
            "/admin/v1/budgets",
            headers=ws_admin_headers,
            json={
                "scope": "workspace",
                "target": other_ws,
                "limit_usd": 1,
                "window": "month",
            },
        )
        assert clamped.status_code == 201
        assert clamped.json()["budget"]["target"] == ws_id
        assert clamped.json()["budget"]["workspace_id"] == ws_id

        # Workspace-scoped admin key sees alerts for its workspace only.
        from opengateway.budgets import SpendRecord

        now = now_iso()
        for alert_id, alert_ws in (("alr_ws_visible", ws_id), ("alr_ws_hidden", other_ws)):
            get_store().insert_alert(
                {
                    "id": alert_id,
                    "budget_id": f"bgt_{alert_id}",
                    "scope": "workspace",
                    "target": alert_ws,
                    "window": "month",
                    "period_key": "month:2026-12",
                    "window_start": now,
                    "window_end": None,
                    "resets_at": None,
                    "thresholds": [50.0],
                    "threshold_percent": 50.0,
                    "limit_usd": 100.0,
                    "spent_usd": 60.0,
                    "message": "workspace budget alert",
                    "key_id": None,
                    "person_id": None,
                    "model": None,
                    "workspace_id": alert_ws,
                    "org_id": "org_default",
                    "groups": [],
                    "created_at": now,
                }
            )
        alerts = client.get("/admin/v1/alerts", headers=ws_admin_headers)
        assert alerts.status_code == 200
        ids = {item["id"] for item in alerts.json()["alerts"]}
        assert "alr_ws_visible" in ids
        assert "alr_ws_hidden" not in ids

        # Spend rows are filtered to the workspace as well.
        get_store().insert_spend(
            SpendRecord(
                id="spend_cp_ws",
                occurred_at=now,
                accepted_at=now,
                key_id=key_id,
                person_id=user_id,
                model="local-writer",
                workspace_id=ws_id,
                org_id="org_default",
                groups=(),
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                cost_usd=0.5,
                priced=True,
            )
        )
        report = client.get("/admin/v1/spend", headers=ws_admin_headers)
        assert report.status_code == 200
        assert report.json()["count"] == 1
        assert report.json()["records"][0]["workspace_id"] == ws_id


def test_dialect_routes_enforce_budgets_headers_and_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _setup(monkeypatch)
    _register_provider(["ok"])
    create_budget(scope="key", target="vk_test", limit_usd=10.0, window="month")
    with TestClient(app) as client:
        anthropic = client.post(
            "/v1/messages",
            headers={
                "Authorization": f"Bearer {TENANT_KEY}",
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "local-writer",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert anthropic.status_code == 200
        assert anthropic.headers["x-og-budget-scope"] == "key"

        gemini = client.post(
            "/v1/models/local-writer:generateContent",
            headers={"x-goog-api-key": TENANT_KEY},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert gemini.status_code == 200
        assert gemini.headers["x-og-budget-scope"] == "key"

        responses = client.post(
            "/v1/responses",
            headers=TENANT,
            json={"model": "local-writer", "input": "hi", "max_output_tokens": 16},
        )
        assert responses.status_code == 200
        assert responses.headers["x-og-budget-scope"] == "key"

        create_budget(scope="workspace", target="ws-1", limit_usd=1.0, window="month")
        _insert_spend(cost=50.0, key_id="other-key")
        refused = client.post(
            "/v1/messages",
            headers={
                "Authorization": f"Bearer {TENANT_KEY}",
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "local-writer",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert refused.status_code == 402
        assert refused.headers["x-should-retry"] == "false"
        error = refused.json()["error"]
        assert error["code"] == "budget_exceeded"
        assert error["limit"]["scope"] == "workspace"
        assert "limit_usd" not in error["limit"]
        assert "spent_usd" not in error["limit"]

    report = spend_report(key_id="vk_test")
    assert report["count"] == 3


def test_ops_docs_include_overrun_guidance() -> None:
    docs = Path(__file__).resolve().parent.parent / "docs" / "budgets.md"
    assert docs.exists()
    text = docs.read_text().lower()
    assert "settled" in text
    assert "overshoot" in text or "overrun" in text
    assert "concurrency" in text
