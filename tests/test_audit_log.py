"""Control-plane audit log: events, retention, API and integration (#142)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.audit import (
    AuditRetentionPolicy,
    SQLiteAuditStore,
    audit_status,
    list_audit_events,
    record_audit_event,
)
from opengateway.config import get_settings
from opengateway.credentials.crypto import generate_kek_file
from opengateway.main import app

ROOT_KEY = "sk-root-audit-secret-9876"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
INGEST_TOKEN = "og-ingest-audit-token"


def _configure_store(monkeypatch: pytest.MonkeyPatch) -> None:
    kek_path = Path.cwd() / "kek.bin"
    generate_kek_file(kek_path)
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "provider-credentials.json"))
    get_settings.cache_clear()


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("TRACE_INGEST_TOKEN", INGEST_TOKEN)
    get_settings.cache_clear()


def test_credential_and_toggle_mutations_are_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_store(monkeypatch)
    with TestClient(app) as client:
        created = client.post(
            "/admin/v1/provider-credentials",
            json={
                "name": "OPENAI_API_KEY",
                "provider": "openai",
                "kind": "key",
                "value": "sk-super-secret",
            },
            headers=ROOT,
        )
        assert created.status_code == 201
        updated = client.put(
            "/admin/v1/provider-credentials/OPENAI_API_KEY",
            json={"provider": "openai", "value": "sk-rotated-secret"},
            headers=ROOT,
        )
        assert updated.status_code == 200
        deleted = client.delete("/admin/v1/provider-credentials/OPENAI_API_KEY", headers=ROOT)
        assert deleted.status_code == 200
        toggle = client.post(
            "/observability/trace-recording", json={"enabled": False}, headers=ROOT
        )
        assert toggle.status_code == 200

        listed = client.get("/admin/v1/audit?limit=50", headers=ROOT)
        assert listed.status_code == 200
        events = listed.json()["events"]
        assert listed.json()["count"] == len(events)
        mutations = [
            event
            for event in events
            if event["action"].startswith(("credential.", "observability."))
        ]
        by_action = {event["action"]: event for event in mutations}
        assert set(by_action) == {
            "credential.create",
            "credential.update",
            "credential.delete",
            "observability.trace_recording",
        }
        create = by_action["credential.create"]
        assert create["actor"] == "root"
        assert create["target"] == "OPENAI_API_KEY"
        assert create["timestamp"]
        assert create["details"] == {"provider": "openai", "kind": "key"}
        assert by_action["credential.update"]["action"] == "credential.update"
        assert by_action["credential.delete"]["target"] == "OPENAI_API_KEY"
        assert by_action["observability.trace_recording"]["target"] == "trace-recording"
        assert by_action["observability.trace_recording"]["details"] == {"enabled": False}
        serialised = json.dumps(events)
        assert "sk-super-secret" not in serialised
        assert "sk-rotated-secret" not in serialised


def test_auth_failures_are_audited_without_recording_model_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    with TestClient(app) as client:
        denied = client.get(
            "/observability/traces", headers={"Authorization": "Bearer sk-wrong-key-123456"}
        )
        assert denied.status_code == 401
        missing = client.get("/admin/v1/provider-credentials")
        assert missing.status_code == 401
        # A valid model request is not a control-plane mutation and valid
        # model auth is not written to the audit log.
        model = client.post(
            "/v1/chat/completions",
            json={"model": "unknown-model", "messages": [{"role": "user", "content": "x"}]},
            headers={**ROOT, "X-Request-Id": "audit-model-1"},
        )
        assert model.status_code == 404
        assert list_audit_events(action="auth.success") == []
        events = client.get("/observability/audit?action=auth.failure", headers=ROOT)
        assert events.status_code == 200
        failures = events.json()["events"]
        assert len(failures) == 2
        assert {event["action"] for event in failures} == {"auth.failure"}
        assert all(event["outcome"] == "denied" for event in failures)
        assert all(event["target"].startswith(("/observability/", "/admin/")) for event in failures)
        serialised = json.dumps(failures)
        assert "sk-wrong-key-123456" not in serialised


def test_audit_read_endpoints_require_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    with TestClient(app) as client:
        assert client.get("/admin/v1/audit").status_code == 401
        ingest = {"Authorization": f"Bearer {INGEST_TOKEN}"}
        assert client.get("/admin/v1/audit", headers=ingest).status_code == 401
        assert client.get("/observability/audit", headers=ingest).status_code == 401
        assert client.get("/admin/v1/audit", headers=ROOT).status_code == 200
        assert client.get("/observability/audit", headers=ROOT).status_code == 200


def test_audit_filters_by_actor_action_target(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    record_audit_event("alice", "credential.create", "OPENAI_API_KEY")
    record_audit_event("bob", "credential.update", "ANTHROPIC_API_KEY")
    assert len(list_audit_events()) == 2
    assert len(list_audit_events(actor="alice")) == 1
    assert len(list_audit_events(action="credential.update")) == 1
    assert len(list_audit_events(target="OPENAI_API_KEY")) == 1


def test_audit_retention_age_and_event_limits(tmp_path: Any) -> None:
    now = 2_000_000_000.0
    store = SQLiteAuditStore(
        str(tmp_path / "audit.sqlite3"),
        AuditRetentionPolicy(max_age_days=30, max_events=2, max_count=None),
    )
    for index in range(4):
        store.insert(
            {
                "created_at": now - 100 + index,
                "timestamp": "2026-01-01T00:00:00+00:00",
                "actor": "root",
                "action": "test",
                "target": str(index),
            }
        )
    store.insert(
        {
            "created_at": now - 31 * 86400,
            "timestamp": "old",
            "actor": "root",
            "action": "test",
            "target": "old",
        }
    )
    deleted = store.sweep(now=now)
    assert deleted == 3
    remaining = store.list_events(limit=10)
    assert {event["target"] for event in remaining} == {"2", "3"}
    store.close()


def test_audit_event_limit_enforced_through_record_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIT_RETENTION_MAX_EVENTS", "2")
    get_settings.cache_clear()
    for index in range(4):
        assert record_audit_event("root", "test", f"t{index}")
    events = list_audit_events(limit=10)
    assert {event["target"] for event in events} == {"t2", "t3"}


def test_audit_can_be_disabled_and_store_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIT_ENABLED", "false")
    get_settings.cache_clear()
    assert record_audit_event("root", "test", "t") is False
    status = audit_status()
    assert status["state"] == "disabled"
    assert status["enabled"] is False

    monkeypatch.setenv("AUDIT_ENABLED", "true")
    get_settings.cache_clear()

    class BrokenStore:
        kind = "broken"

        def insert(self, event: Any) -> None:
            raise RuntimeError("disk full")

        def list_events(self, **kwargs: Any) -> Any:
            raise RuntimeError("disk full")

        def sweep(self, now: float | None = None) -> int:
            return 0

        def close(self) -> None:
            return None

    monkeypatch.setattr("opengateway.audit.get_audit_store", lambda settings=None: BrokenStore())
    assert record_audit_event("root", "test", "t") is False
    status = audit_status()
    assert status["state"] == "degraded"
    assert status["last_error"] == "RuntimeError"
    assert "disk full" not in status["last_error"]


def test_observability_status_includes_export_ingest_and_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    with TestClient(app) as client:
        status = client.get("/observability/status")
    assert status.status_code == 200
    payload = status.json()
    assert payload["ingest"]["token_configured"] is True
    assert payload["ingest"]["enabled"] is True
    assert payload["audit"]["enabled"] is True
    assert "export" in payload
