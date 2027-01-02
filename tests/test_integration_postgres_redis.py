"""Integration tests against real PostgreSQL and Redis.

The unit tests fake both backends, which hides SQL, type decoding and event
loop problems. These tests skip unless the matching URL is set:

    TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:PORT/db
    TEST_REDIS_URL=redis://127.0.0.1:PORT/0

Each Postgres test creates and drops its own database, so the role needs
``CREATEDB``. Redis tests use unique key ids and never flush the server.
Providers are stubbed; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import redis
from fastapi.testclient import TestClient

from opengateway import budgets, migrate
from opengateway.config import get_settings
from opengateway.key_hashes import legacy_hash_secret
from opengateway.main import app
from opengateway.mojo_bridge import ratelimit
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.db import reset_store_cache
from opengateway.response_store import get_response_store
from tests.dialect_utils import configure_route, install_fake_provider
from tests.test_mojo_bridge import _register_fake_provider

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
REDIS_URL = os.environ.get("TEST_REDIS_URL", "")

needs_postgres = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL is not set")

ROOT_KEY = "sk-root-integration-key-0123456789"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
TOKEN = "sk-og-integration-tenant-key"
TENANT = {"Authorization": f"Bearer {TOKEN}"}
BODY = {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]}
USAGE = {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}
# One settled request costs 0.1 + 0.2 = 0.3 USD.
ROUTE = {
    "model": "local-writer",
    "primary": "opengateway.providers.fake",
    "input_price_per_1k": 0.1,
    "output_price_per_1k": 0.2,
}


def _query(url: str, sql: str, *args: Any) -> list[Any]:
    async def run() -> list[Any]:
        conn = await asyncpg.connect(url)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()

    return asyncio.run(run())


def _configure(monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("ROUTES_JSON", json.dumps([ROUTE]))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_backends() -> Iterator[None]:
    reset_store_cache()
    ratelimit.reset_limiter_cache()
    yield
    reset_store_cache()
    ratelimit.reset_limiter_cache()


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A migrated, empty database that is dropped after the test."""
    name = f"og_test_{uuid.uuid4().hex}"
    _query(DATABASE_URL, f'CREATE DATABASE "{name}"')
    url = urlunsplit(urlsplit(DATABASE_URL)._replace(path=f"/{name}"))
    try:
        migrate.migrate(url)
        _configure(monkeypatch, DATABASE_URL=url)
        _register_fake_provider(["ok"], usage=USAGE)
        yield url
    finally:
        _query(DATABASE_URL, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _insert_key(url: str, *, token_hash: str | None = None, **columns: Any) -> str:
    """Insert a ``virtual_keys`` row the way an operator would, return its id."""
    key_id = f"vk_{uuid.uuid4().hex}"
    row = {"key_id": key_id, "key_hash": token_hash or _hash_key(TOKEN), **columns}
    names = ", ".join(row)
    params = ", ".join(f"${index}" for index in range(1, len(row) + 1))
    _query(url, f"INSERT INTO virtual_keys ({names}) VALUES ({params})", *row.values())
    return key_id


def _key_column(url: str, key_id: str, column: str) -> Any:
    return _query(url, f"SELECT {column} FROM virtual_keys WHERE key_id = $1", key_id)[0][0]


def _chat(headers: dict[str, str] = TENANT, **body: Any) -> Any:
    with TestClient(app) as client:
        return client.post("/v1/chat/completions", json={**BODY, **body}, headers=headers)


# -- Schema ------------------------------------------------------------------


@needs_postgres
def test_migrate_is_repeatable_and_passes_the_schema_check(database: str) -> None:
    migrate.migrate(database)

    assert migrate.check(database) == []


# -- Virtual key auth --------------------------------------------------------


@needs_postgres
def test_virtual_key_is_served(database: str) -> None:
    _insert_key(database)

    response = _chat()

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "ok"


@needs_postgres
def test_unknown_and_revoked_keys_are_rejected(database: str) -> None:
    assert _chat().status_code == 401

    key_id = _insert_key(database)
    assert _chat().status_code == 200
    _query(database, "UPDATE virtual_keys SET revoked_at = now() WHERE key_id = $1", key_id)

    assert _chat().status_code == 401


@needs_postgres
@pytest.mark.parametrize(
    ("models", "status"), [(["local-writer"], 200), (["other-model"], 403), ([], 403)]
)
def test_virtual_key_model_allow_list(database: str, models: list[str], status: int) -> None:
    _insert_key(database, models=json.dumps(models))

    assert _chat().status_code == status


@needs_postgres
def test_virtual_key_groups_are_decoded(database: str) -> None:
    _insert_key(database, groups=json.dumps(["eng", "ops"]))
    budgets.create_budget(scope="group", target="ops", limit_usd=0.0001)

    assert _chat(max_tokens=1000).status_code == 402


@needs_postgres
def test_legacy_sha256_hash_is_upgraded(database: str) -> None:
    key_id = _insert_key(database, token_hash=legacy_hash_secret(TOKEN))

    assert _chat().status_code == 200
    assert _key_column(database, key_id, "key_hash") == _hash_key(TOKEN)


# -- Usage recording and budgets ---------------------------------------------


@needs_postgres
@pytest.mark.parametrize("stream", [False, True])
def test_usage_is_recorded(database: str, stream: bool) -> None:
    key_id = _insert_key(database)

    response = _chat(stream=stream)

    assert response.status_code == 200, response.text
    assert _key_column(database, key_id, "budget_used") == 2000
    rows = _query(database, "SELECT * FROM governance_spend WHERE key_id = $1", key_id)
    assert [row["total_tokens"] for row in rows] == [2000]
    assert rows[0]["cost_usd"] == pytest.approx(0.3)


@needs_postgres
def test_token_budget_stops_the_key(database: str) -> None:
    _insert_key(database, max_budget=2000.0)
    assert _chat().status_code == 200

    response = _chat()

    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_exceeded"


@needs_postgres
def test_cost_budget_stops_the_key_and_releases_reservations(database: str) -> None:
    key_id = _insert_key(database)
    budgets.create_budget(scope="key", target=key_id, limit_usd=0.4)

    first = _chat(max_tokens=1000)
    second = _chat(max_tokens=1000)

    assert first.status_code == 200, first.text
    assert second.status_code == 402
    assert second.json()["error"]["code"] == "budget_exceeded"
    assert _query(database, "SELECT * FROM governance_reservations") == []


@needs_postgres
def test_money_survives_a_round_trip_at_full_precision(database: str) -> None:
    created = budgets.create_budget(scope="key", target="vk", limit_usd=100.1)

    stored = budgets.get_budget(created.id)

    assert stored is not None
    assert stored.limit_usd == 100.1


@needs_postgres
def test_money_columns_from_an_older_schema_are_widened(database: str) -> None:
    created = budgets.create_budget(scope="key", target="vk", limit_usd=100.1)
    _query(database, "ALTER TABLE governance_budgets ALTER COLUMN limit_usd TYPE REAL")
    budgets.reset_store_cache()

    stored = budgets.get_budget(created.id)
    assert stored is not None
    assert stored.limit_usd == 100.1


@needs_postgres
def test_concurrent_reservations_cannot_oversubscribe(database: str) -> None:
    # Each request reserves about 0.2 USD, so exactly one fits under 0.3.
    budgets.create_budget(scope="key", target="vk", limit_usd=0.3)
    route = SimpleNamespace(**ROUTE, max_output_tokens=None)

    def attempt(_: int) -> bool:
        try:
            budgets.evaluate_request(
                budgets.LimitContext(key_id="vk"),
                "local-writer",
                {**BODY, "max_tokens": 1000},
                route=route,
            )
        except budgets.BudgetExceededError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(attempt, range(8)))

    assert admitted.count(True) == 1


# -- Rate limits -------------------------------------------------------------


@pytest.fixture
def frozen_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every check in one minute bucket so the counts are exact."""
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_030.0))


def _redis_keys(pattern: str) -> list[str]:
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        return list(client.scan_iter(pattern))
    finally:
        client.close()


@needs_postgres
@needs_redis
def test_rpm_limit(database: str, monkeypatch: pytest.MonkeyPatch, frozen_window: None) -> None:
    _configure(monkeypatch, REDIS_URL=REDIS_URL, RATE_LIMIT_FAILURE_MODE="fail-closed")
    key_id = _insert_key(database, rpm_limit=2)

    statuses = [_chat().status_code for _ in range(3)]

    assert statuses == [200, 200, 429]
    assert len(_redis_keys(f"opengateway:ratelimit:{key_id}:*")) == 1


@needs_postgres
@needs_redis
def test_tpm_limit(database: str, monkeypatch: pytest.MonkeyPatch, frozen_window: None) -> None:
    _configure(monkeypatch, REDIS_URL=REDIS_URL, RATE_LIMIT_FAILURE_MODE="fail-closed")
    key_id = _insert_key(database, tpm_limit=1500)

    first = _chat(max_tokens=1000)
    second = _chat(max_tokens=1000)

    assert first.status_code == 200, first.text
    assert second.status_code == 429
    assert second.headers["x-og-limit-kind"] == "tpm"
    assert len(_redis_keys(f"opengateway:ratelimit:tpm:{key_id}:*")) == 1


# -- Response storage --------------------------------------------------------


def _continue_conversation(monkeypatch: pytest.MonkeyPatch) -> str:
    """Create a response, continue it, and return the first response id."""
    module = "opengateway.providers.fake_responses_store"
    received = install_fake_provider(monkeypatch, module, content="answer")
    configure_route(monkeypatch, model="resp-store", module_name=module)
    with TestClient(app) as client:
        first = client.post(
            "/v1/responses", json={"model": "resp-store", "input": "one"}, headers=ROOT
        )
        assert first.status_code == 200, first.text
        second = client.post(
            "/v1/responses",
            json={
                "model": "resp-store",
                "input": "two",
                "previous_response_id": first.json()["id"],
            },
            headers=ROOT,
        )
        assert second.status_code == 200, second.text
    assert [message["role"] for message in received[-1].messages] == ["user", "assistant", "user"]
    return str(first.json()["id"])


def _assert_store_isolates_and_deletes(response_id: str) -> None:
    store = get_response_store()
    assert store.load(response_id, "root") is not None
    assert store.load(response_id, "someone-else") is None
    store.delete(response_id)
    assert store.load(response_id, "root") is None


@needs_postgres
def test_responses_are_stored_in_postgres(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    response_id = _continue_conversation(monkeypatch)

    assert get_response_store().kind == "postgres"
    rows = _query(database, "SELECT id FROM response_store WHERE id = $1", response_id)
    assert len(rows) == 1
    _assert_store_isolates_and_deletes(response_id)


@needs_postgres
def test_expired_postgres_responses_are_purged(database: str) -> None:
    store = get_response_store()
    store.save("resp_old", "vk", {"a": 1}, 0)
    store.save("resp_new", "vk", {"a": 2}, 60)

    assert store.purge_expired() == 1
    assert store.load("resp_new", "vk") == {"a": 2}


@needs_redis
def test_responses_are_stored_in_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, REDIS_URL=REDIS_URL)

    response_id = _continue_conversation(monkeypatch)

    assert get_response_store().kind == "redis"
    client = redis.Redis.from_url(REDIS_URL)
    try:
        assert client.ttl(f"opengateway:response:{response_id}") > 0
    finally:
        client.close()
    _assert_store_isolates_and_deletes(response_id)
