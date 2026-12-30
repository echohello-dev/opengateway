"""State/data-plane/tenancy regressions from the core red-team review."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.audit import (
    AuditRetentionPolicy,
    PostgresAuditStore,
    record_audit_event,
)
from opengateway.budgets import get_store as get_governance_store
from opengateway.budgets import reset_store_cache as reset_budget_store_cache
from opengateway.config import get_settings
from opengateway.control_plane.store import SQLiteControlPlaneStore
from opengateway.credentials.store import (
    EncryptedFileCredentialStore,
    StoredCredentialRecord,
)
from opengateway.main import app
from opengateway.response_store import (
    PostgresResponseStore,
    SQLiteResponseStore,
    purge_expired_responses,
    reset_response_purge_state,
    reset_response_store_cache,
)
from opengateway.traces import (
    PostgresTraceStore,
    RetentionPolicy,
    reset_observability_state,
    reset_trace_store_cache,
)


class _FakeDB:
    def __init__(self) -> None:
        self.schema_execs = 0
        self.cp_payload: str | None = None


class _FakeTransaction:
    async def __aenter__(self) -> _FakeTransaction:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeConnection:
    def __init__(self, db: _FakeDB) -> None:
        self.db = db

    async def execute(self, query: str, *args: Any) -> str:
        compact = " ".join(query.split())
        if "CREATE TABLE" in compact:
            self.db.schema_execs += 1
            return "CREATE"
        if compact.startswith("UPDATE control_plane_state"):
            self.db.cp_payload = str(args[0])
            return "UPDATE 1"
        if compact.startswith("INSERT INTO control_plane_state") and self.db.cp_payload is None:
            self.db.cp_payload = str(args[0])
        if compact.startswith("DELETE"):
            return "DELETE 0"
        return "INSERT 0 1"

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        compact = " ".join(query.split())
        if "FROM control_plane_state" in compact:
            if self.db.cp_payload is None:
                return None
            return {"payload": self.db.cp_payload}
        return None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        return []

    async def close(self) -> None:
        return None

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()


def _install_fake_asyncpg(monkeypatch: pytest.MonkeyPatch) -> _FakeDB:
    db = _FakeDB()
    module = types.ModuleType("asyncpg")

    async def connect(_url: str) -> _FakeConnection:
        return _FakeConnection(db)

    module.connect = connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "asyncpg", module)
    return db


async def test_postgres_stores_work_from_running_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _install_fake_asyncpg(monkeypatch)
    now = time.time()

    traces = PostgresTraceStore("postgresql://example/db", RetentionPolicy(max_count=10))
    traces.insert(
        {
            "request_id": "req-async",
            "_store_key": "trace:ws:key:abc",
            "created_at": now,
            "outcome": "success",
        }
    )
    assert traces.get("req-async") is None
    assert traces.list_recent(limit=5) == []
    assert traces.sweep(now=now) == 0
    assert db.schema_execs == 1

    audit = PostgresAuditStore("postgresql://example/db", AuditRetentionPolicy())
    audit.insert(
        {
            "created_at": now,
            "timestamp": "2026-12-31T00:00:00Z",
            "actor": "root",
            "action": "test",
            "target": "x",
        }
    )
    assert audit.list_events(limit=5) == []
    assert audit.sweep(now=now) == 0
    assert db.schema_execs == 2

    responses = PostgresResponseStore("postgresql://example/db")
    responses.save("resp_1", "key", {"messages": []}, 60)
    assert responses.load("resp_1", "key") is None
    responses.delete("resp_1")
    assert responses.purge_expired() == 0
    assert db.schema_execs == 3

    from opengateway.control_plane.store import PostgresControlPlaneStore

    control = PostgresControlPlaneStore("postgresql://example/db")

    def mutate(state: dict[str, Any]) -> int:
        state["workspaces"]["ws"] = {"id": "ws", "slug": "one"}
        return len(state["workspaces"])

    assert control.update(mutate) == 1
    assert db.schema_execs == 4
    assert db.cp_payload is not None and "ws" in db.cp_payload


def test_control_plane_store_update_serialises_replicas(tmp_path: Path) -> None:
    path = tmp_path / "control-plane.sqlite3"
    seed = SQLiteControlPlaneStore(path)
    seed.update(lambda state: state["workspaces"].setdefault("ws", {"count": 0}))
    stores = [SQLiteControlPlaneStore(path), SQLiteControlPlaneStore(path)]
    errors: list[BaseException] = []

    def worker(store: SQLiteControlPlaneStore) -> None:
        try:
            for _ in range(15):

                def mutate(state: dict[str, Any]) -> None:
                    workspace = state["workspaces"]["ws"]
                    time.sleep(0.002)
                    workspace["count"] = int(workspace.get("count", 0)) + 1

                store.update(mutate)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    final = stores[0].load()
    assert final is not None
    assert final["workspaces"]["ws"]["count"] == 30


def test_credential_store_updates_are_atomic_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    stores = [EncryptedFileCredentialStore(path), EncryptedFileCredentialStore(path)]
    errors: list[BaseException] = []

    def worker(store: EncryptedFileCredentialStore, prefix: str) -> None:
        try:
            for index in range(10):
                name = f"{prefix}_{index}"
                store.put_record(
                    StoredCredentialRecord(
                        name=name,
                        provider="openai",
                        kind="key",
                        envelope={"key_id": name, "nonce": "n", "ciphertext": "c", "mac": "m"},
                        created_at="2026-01-01T00:00:00Z",
                        updated_at="2026-01-01T00:00:00Z",
                    )
                )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(stores[0], "a")),
        threading.Thread(target=worker, args=(stores[1], "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    names = {record.name for record in EncryptedFileCredentialStore(path).list_records()}
    assert names == {f"a_{i}" for i in range(10)} | {f"b_{i}" for i in range(10)}


def test_response_store_purge_removes_expired_rows(tmp_path: Path) -> None:
    store = SQLiteResponseStore(str(tmp_path / "responses.sqlite3"))
    store.save("resp_old", "key", {"messages": []}, -1.0)
    time.sleep(0.002)
    store.save("resp_live", "key", {"messages": []}, 60.0)
    assert purge_expired_responses(force=True, store=store) == 1
    assert store.load("resp_old", "key") is None
    assert store.load("resp_live", "key") == {"messages": []}
    reset_response_purge_state()


async def test_open_dialect_stream_releases_lease_on_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import opengateway.dialects.pipeline as pipeline

    released: list[int] = []

    class _Lease:
        def release(self) -> None:
            released.append(1)

    closed: list[int] = []

    async def failing_stream(*_args: Any, **_kwargs: Any) -> Any:
        try:
            raise ValueError("unexpected")
            yield ""
        finally:
            closed.append(1)

    monkeypatch.setattr(pipeline, "_create_stream", lambda *_a, **_k: failing_stream())
    prepared = SimpleNamespace(lease=_Lease())
    with pytest.raises(ValueError):
        await pipeline.open_dialect_stream(prepared, trace=SimpleNamespace())  # type: ignore[arg-type]
    assert released == [1]
    assert closed == [1]


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    root = "sk-root-dataplane-secret-9876"
    monkeypatch.setenv("ROOT_KEY", root)
    monkeypatch.setenv("CONTROL_PLANE_DB_PATH", str(tmp_path / "control-plane.sqlite3"))
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "audit.sqlite3"))
    monkeypatch.setenv("BUDGET_DB_PATH", str(tmp_path / "budgets.sqlite3"))
    monkeypatch.setenv("TRACE_DB_PATH", str(tmp_path / "traces.sqlite3"))
    monkeypatch.setenv("RESPONSE_STORE_PATH", str(tmp_path / "responses.sqlite3"))
    monkeypatch.setenv("ALERT_EVAL_INTERVAL_SECONDS", "0")
    get_settings.cache_clear()
    reset_trace_store_cache()
    reset_observability_state()
    reset_budget_store_cache()
    reset_response_store_cache()
    yield root
    get_settings.cache_clear()
    reset_trace_store_cache()
    reset_observability_state()
    reset_budget_store_cache()
    reset_response_store_cache()


def _headers(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _scoped_operator(
    client: TestClient,
    root_key: str,
    workspace_id: str,
) -> dict[str, str]:
    session = client.post("/admin/v1/sessions", json={}, headers=_headers(root_key))
    assert session.status_code == 201
    token = session.json()["session_token"]
    created = client.post(
        "/admin/v1/admin-keys",
        json={"name": "ws-operator", "preset": "operator", "workspace_id": workspace_id},
        headers=_headers(token),
    )
    assert created.status_code == 201
    return _headers(created.json()["admin_key"]["secret"])


def test_audit_and_delivery_reads_are_workspace_scoped(isolated_env: str) -> None:
    root = isolated_env
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC).isoformat()
    with TestClient(app) as client:
        ws_a = client.post(
            "/admin/v1/workspaces", json={"slug": "alpha", "name": "Alpha"}, headers=_headers(root)
        ).json()["workspace"]["id"]
        ws_b = client.post(
            "/admin/v1/workspaces", json={"slug": "beta", "name": "Beta"}, headers=_headers(root)
        ).json()["workspace"]["id"]
        # Creating keys records control-plane audit events tagged by workspace.
        client.post(
            f"/admin/v1/workspaces/{ws_a}/keys", json={"name": "a-key"}, headers=_headers(root)
        )
        client.post(
            f"/admin/v1/workspaces/{ws_b}/keys", json={"name": "b-key"}, headers=_headers(root)
        )
        scoped_a = _scoped_operator(client, root, ws_a)

        events = client.get("/admin/v1/audit-events?action=key.create", headers=scoped_a)
        assert events.status_code == 200
        items = events.json()["events"]
        assert items
        assert all(item.get("workspace_id") == ws_a for item in items)

        record_audit_event("root", "scope.alpha", "a", workspace_id=ws_a)
        record_audit_event("root", "scope.beta", "b", workspace_id=ws_b)
        record_audit_event("root", "scope.global", "g")
        scoped_events = client.get("/admin/v1/audit?action=scope.alpha", headers=scoped_a)
        assert scoped_events.status_code == 200
        assert [event["target"] for event in scoped_events.json()["events"]] == ["a"]
        hidden = client.get("/admin/v1/audit?action=scope.beta", headers=scoped_a)
        assert hidden.status_code == 200
        assert hidden.json()["events"] == []
        global_hidden = client.get("/admin/v1/audit?action=scope.global", headers=scoped_a)
        assert global_hidden.status_code == 200
        assert global_hidden.json()["events"] == []
        root_events = client.get("/admin/v1/audit?action=scope.beta", headers=_headers(root))
        assert len(root_events.json()["events"]) == 1

        store = get_governance_store()
        for alert_id, ws in (("alr_a", ws_a), ("alr_b", ws_b)):
            store.insert_alert(
                {
                    "id": alert_id,
                    "budget_id": f"bud_{ws}",
                    "scope": "workspace",
                    "target": ws,
                    "window": "day",
                    "period_key": "day:2026-12-31",
                    "window_start": "2026-12-31T00:00:00Z",
                    "window_end": "2027-01-01T00:00:00Z",
                    "resets_at": None,
                    "thresholds": [50.0],
                    "threshold_percent": 50.0,
                    "limit_usd": 100.0,
                    "spent_usd": 50.0,
                    "message": f"secret-{ws}",
                    "key_id": None,
                    "person_id": None,
                    "model": None,
                    "workspace_id": ws,
                    "org_id": "org_default",
                    "groups": [],
                    "created_at": now,
                }
            )
            store.save_delivery(
                {
                    "id": f"dlv_{ws}",
                    "alert_id": alert_id,
                    "channel_id": None,
                    "channel_kind": "slack",
                    "recipient": None,
                    "recipient_role": "admin",
                    "redacted": False,
                    "status": "sent",
                    "attempts": 1,
                    "max_attempts": 5,
                    "last_error": None,
                    "payload": {"subject": "s", "body": f"secret-{ws}"},
                    "created_at": now,
                    "updated_at": now,
                    "next_attempt_at": None,
                    "sent_at": now,
                }
            )

        deliveries = client.get("/admin/v1/alert-deliveries", headers=scoped_a)
        assert deliveries.status_code == 200
        assert [item["id"] for item in deliveries.json()["deliveries"]] == [f"dlv_{ws_a}"]
        denied_retry = client.post(f"/admin/v1/alert-deliveries/dlv_{ws_b}/retry", headers=scoped_a)
        assert denied_retry.status_code == 404
        assert denied_retry.json()["error"]["code"] == "not_found"
        own_retry = client.post(f"/admin/v1/alert-deliveries/dlv_{ws_a}/retry", headers=scoped_a)
        assert own_retry.status_code == 200
        assert own_retry.json()["delivery"]["id"] == f"dlv_{ws_a}"
        denied_process = client.post(
            "/admin/v1/alert-deliveries/process?force=true", headers=scoped_a
        )
        assert denied_process.status_code == 403
        denied_eval = client.post("/admin/v1/alerts/evaluate", headers=scoped_a)
        assert denied_eval.status_code == 403


def test_alert_visibility_denies_unqualified_alerts_to_scoped_admins() -> None:
    from opengateway.alerts import Actor, alert_visibility

    unqualified = {
        "scope": "key",
        "workspace_id": None,
        "org_id": None,
        "key_id": "other-key",
        "person_id": None,
    }
    scoped_admin = Actor(id="admin-key", role="admin", workspace_id="ws-a", org_id="org_default")
    scoped_workspace_admin = Actor(
        id="wa", role="workspace_admin", workspace_id="ws-a", org_id="org_default"
    )
    scoped_viewer = Actor(id="view", role="viewer", workspace_id="ws-a", org_id="org_default")
    assert alert_visibility(scoped_admin, unqualified) == (False, False)
    assert alert_visibility(scoped_workspace_admin, unqualified) == (False, False)
    assert alert_visibility(scoped_viewer, {"scope": "workspace", **unqualified}) == (
        False,
        False,
    )
    org_wide = Actor(id="root", role="admin")
    assert alert_visibility(org_wide, unqualified) == (True, True)


def test_json_body_size_and_depth_limits(
    isolated_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = isolated_env
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "64")
    get_settings.cache_clear()
    with TestClient(app) as client:
        oversized = client.post(
            "/v1/chat/completions",
            content=json.dumps(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "x" * 200}],
                }
            ).encode(),
            headers={**_headers(root), "Content-Type": "application/json"},
        )
        assert oversized.status_code == 400
        assert oversized.json()["error"]["code"] == "invalid_request"
        assert "maximum size" in oversized.json()["error"]["message"]

    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "100000")
    monkeypatch.setenv("MAX_JSON_DEPTH", "4")
    get_settings.cache_clear()
    deep = '{"model":"gpt-4o-mini","messages":[],"extra":' + "[" * 10 + "]" * 10 + "}"
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            content=deep.encode(),
            headers={**_headers(root), "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"
        assert "nesting" in response.json()["error"]["message"]

    from opengateway.mojo_bridge import _parse_json_object

    with pytest.raises(Exception) as info:
        _parse_json_object(deep)
    assert getattr(info.value, "code", None) == "invalid_request"


def test_request_ids_without_collision_and_invalid_ids_rejected(
    isolated_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opengateway.request_id import request_id_from_headers

    assert request_id_from_headers([(b"x-request-id", b"bad id")]).startswith("req-")
    assert request_id_from_headers([(b"x-request-id", b"a" * 400)]).startswith("req-")
    assert request_id_from_headers([(b"x-request-id", b"good-id_1")]) == "good-id_1"

    from opengateway.traces import SQLiteTraceStore, TraceContext, record_trace

    store = SQLiteTraceStore(":memory:", RetentionPolicy())
    first = TraceContext(
        request_id="same-id",
        headers={},
        key_id="key-a",
        authorization="Bearer a",
        workspace="ws-a",
    )
    first.finish_success(usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
    second = TraceContext(
        request_id="same-id",
        headers={},
        key_id="key-b",
        authorization="Bearer b",
        workspace="ws-b",
    )
    second.finish_success(usage={"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4})
    assert first.record["_store_key"] != second.record["_store_key"]
    record_trace(first.record, store=store, export=False, sweep=False)
    record_trace(second.record, store=store, export=False, sweep=False)
    assert len(store.list_recent(limit=10)) == 2
    # Direct overwrite of an ingested trace key by a client request id is impossible.
    ingested = {
        "request_id": "otlp:t:s",
        "_store_key": "otlp:trace:span",
        "created_at": 1.0,
        "outcome": "success",
    }
    third = TraceContext(
        request_id="otlp:t:s",
        headers={},
        key_id="key-c",
        authorization="Bearer c",
        workspace="ws-c",
    )
    third.finish_success()
    record_trace(ingested, store=store, export=False, sweep=False)
    record_trace(third.record, store=store, export=False, sweep=False)
    assert store.get("otlp:trace:span") is not None
    assert store.get("otlp:trace:span")["outcome"] == "success"
    assert len(store.list_recent(limit=10)) == 4
    store.close()
