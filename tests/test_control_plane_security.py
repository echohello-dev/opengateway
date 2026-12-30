"""Regression tests for control-plane, alert, storage and CLI hardening."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.alerts import _dispatch_alert
from opengateway.audit import SQLiteAuditStore, reset_audit_state, reset_audit_store_cache
from opengateway.budgets import get_store
from opengateway.config import get_settings
from opengateway.control_plane.constants import ALL_SCOPES
from opengateway.control_plane.service import ControlPlaneService
from opengateway.errors import PermissionDeniedError
from opengateway.main import app, run_retention_sweep
from opengateway.traces import (
    get_trace,
    get_trace_store,
    recording_enabled,
    reset_observability_state,
    reset_trace_store_cache,
    set_runtime_recording,
)

ROOT_KEY = "sk-root-change-me"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _workspace(client: TestClient, slug: str, headers: dict[str, str] = ROOT) -> dict[str, Any]:
    response = client.post(
        "/admin/v1/workspaces", json={"slug": slug, "name": slug.title()}, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _owner(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={"email": "owner@example.com"}, headers=ROOT)
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


def _invite_session(
    client: TestClient,
    owner: dict[str, str],
    *,
    email: str,
    workspace_id: str,
    workspace_role: str = "workspace_viewer",
) -> dict[str, str]:
    invite = client.post(
        "/admin/v1/invites",
        json={
            "email": email,
            "workspace_id": workspace_id,
            "workspace_role": workspace_role,
        },
        headers=owner,
    )
    assert invite.status_code == 201, invite.text
    accepted = client.post(
        "/dashboard/api/invites/accept",
        json={"token": invite.json()["invite"]["token"], "name": email},
    )
    assert accepted.status_code == 200, accepted.text
    return {"Authorization": f"Bearer {accepted.json()['session_token']}"}


def _insert_alert(
    *,
    alert_id: str,
    scope: str,
    workspace_id: str | None,
    org_id: str | None = "org_default",
) -> None:
    get_store().insert_alert(
        {
            "id": alert_id,
            "budget_id": "bgt_security",
            "scope": scope,
            "target": "org_default",
            "window": "day",
            "period_key": "day:2026-12-31",
            "window_start": "2026-12-31T00:00:00.000000Z",
            "window_end": "2027-01-01T00:00:00.000000Z",
            "resets_at": None,
            "thresholds": [80.0],
            "threshold_percent": 80.0,
            "limit_usd": 100.0,
            "spent_usd": 80.0,
            "message": "budget alert",
            "workspace_id": workspace_id,
            "org_id": org_id,
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
    )


def test_workspace_only_sessions_cannot_read_org_alerts_or_amounts(client: TestClient) -> None:
    owner = _owner(client)
    ws_a = _workspace(client, "alerts-a", owner)
    ws_b = _workspace(client, "alerts-b", owner)
    viewer = _invite_session(
        client,
        owner,
        email="viewer@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_viewer",
    )
    ws_admin = _invite_session(
        client,
        owner,
        email="wsadmin@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_admin",
    )
    _insert_alert(alert_id="alr_org", scope="organisation", workspace_id=None)
    _insert_alert(alert_id="alr_a", scope="workspace", workspace_id=ws_a["id"])
    _insert_alert(alert_id="alr_b", scope="workspace", workspace_id=ws_b["id"])

    viewer_body = client.get("/admin/v1/alerts", headers=viewer).json()
    assert [item["id"] for item in viewer_body["alerts"]] == ["alr_a"]
    assert viewer_body["alerts"][0]["amounts_visible"] is False
    assert "spent_usd" not in viewer_body["alerts"][0]

    admin_body = client.get("/admin/v1/alerts", headers=ws_admin).json()
    assert [item["id"] for item in admin_body["alerts"]] == ["alr_a"]
    assert admin_body["alerts"][0]["amounts_visible"] is True
    assert admin_body["alerts"][0]["spent_usd"] == 80.0

    # Cross-workspace mark-read is denied for both workspace actors.
    assert client.post("/admin/v1/alerts/alr_b/read", headers=viewer).status_code in {403, 404}
    assert client.post("/admin/v1/alerts/alr_org/read", headers=ws_admin).status_code in {
        403,
        404,
    }


def test_alert_channel_scope_roles_and_delivery_retry_boundaries(client: TestClient) -> None:
    owner = _owner(client)
    ws_a = _workspace(client, "chan-a", owner)
    ws_b = _workspace(client, "chan-b", owner)
    ws_admin = _invite_session(
        client,
        owner,
        email="chan-admin@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_admin",
    )

    denied_none = client.post(
        "/admin/v1/alert-channels",
        headers=ws_admin,
        json={
            "name": "org",
            "kind": "slack",
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert denied_none.status_code == 403
    denied_foreign = client.post(
        "/admin/v1/alert-channels",
        headers=ws_admin,
        json={
            "name": "foreign",
            "kind": "slack",
            "workspace_id": ws_b["id"],
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert denied_foreign.status_code == 403
    denied_role = client.post(
        "/admin/v1/alert-channels",
        headers=ws_admin,
        json={
            "name": "admin-role",
            "kind": "slack",
            "workspace_id": ws_a["id"],
            "recipient_role": "admin",
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert denied_role.status_code in {400, 403}

    created = client.post(
        "/admin/v1/alert-channels",
        headers=ws_admin,
        json={
            "name": "team-slack",
            "kind": "slack",
            "workspace_id": ws_a["id"],
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert created.status_code == 201, created.text
    channel_id = created.json()["channel"]["id"]
    assert created.json()["channel"]["recipient_role"] == "workspace_viewer"

    move = client.patch(
        f"/admin/v1/alert-channels/{channel_id}",
        headers=ws_admin,
        json={"workspace_id": ws_b["id"]},
    )
    assert move.status_code in {400, 403}
    org_admin_move = client.patch(
        f"/admin/v1/alert-channels/{channel_id}",
        headers=owner,
        json={"workspace_id": ws_b["id"]},
    )
    assert org_admin_move.status_code == 400
    escalate = client.patch(
        f"/admin/v1/alert-channels/{channel_id}",
        headers=owner,
        json={"recipient_role": "admin"},
    )
    assert escalate.status_code in {400, 403}

    # Duplicate caller-supplied channel ids are rejected.
    custom = client.post(
        "/admin/v1/alert-channels",
        headers=ROOT,
        json={
            "id": "ch_custom_dup",
            "name": "first",
            "kind": "slack",
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert custom.status_code == 201
    duplicate = client.post(
        "/admin/v1/alert-channels",
        headers=ROOT,
        json={
            "id": "ch_custom_dup",
            "name": "second",
            "kind": "slack",
            "webhook_url": "https://hooks.slack.com/services/T/B/X",
        },
    )
    assert duplicate.status_code == 400

    # Nested secret keys are redacted from channel responses.
    nested = client.post(
        "/admin/v1/alert-channels",
        headers=ROOT,
        json={
            "name": "nested",
            "kind": "slack",
            "config": {
                "webhook_url": "https://hooks.slack.com/services/T/B/X",
                "headers": {"Authorization": "Bearer top-secret-token-value"},
                "nested": {"list": [{"password": "hunter2-nested"}]},
            },
        },
    )
    assert nested.status_code == 201, nested.text
    assert "top-secret-token-value" not in nested.text
    assert "hunter2-nested" not in nested.text
    assert nested.json()["channel"]["has_secrets"] is True

    # Organisation alert must not dispatch to a workspace-scoped admin-role channel.
    store = get_store()
    store.save_channel(
        {
            "id": "ch_ws_admin_raw",
            "name": "raw-admin",
            "kind": "slack",
            "config": {"webhook_url": "https://hooks.slack.com/services/T/B/X"},
            "recipient_role": "admin",
            "workspace_id": ws_a["id"],
            "org_id": "org_default",
            "created_at": "2026-12-31T00:00:00Z",
            "updated_at": "2026-12-31T00:00:00Z",
        }
    )
    alert = {
        "id": "alr_org_dispatch",
        "budget_id": "bgt_security",
        "scope": "organisation",
        "workspace_id": None,
        "org_id": "org_default",
        "window": "day",
        "thresholds": [80.0],
        "spent_usd": 80.0,
        "limit_usd": 100.0,
        "message": "budget alert",
        "created_at": "2026-12-31T00:00:00Z",
        "resets_at": None,
    }
    deliveries = _dispatch_alert(alert, store, get_settings(), datetime(2026, 12, 31, tzinfo=UTC))
    assert all(item["channel_id"] != "ch_ws_admin_raw" for item in deliveries)

    # Delivery retry for another workspace's alert returns 404.
    _insert_alert(alert_id="alr_retry_b", scope="workspace", workspace_id=ws_b["id"])
    store.save_delivery(
        {
            "id": "dlv_b",
            "alert_id": "alr_retry_b",
            "channel_id": created.json()["channel"]["id"],
            "channel_kind": "slack",
            "recipient": "slack-webhook",
            "recipient_role": "workspace_viewer",
            "redacted": True,
            "status": "failed",
            "attempts": 1,
            "max_attempts": 3,
            "last_error": "failed",
            "payload": {"subject": "s", "body": "b"},
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "next_attempt_at": None,
            "sent_at": None,
        }
    )
    retry = client.post("/admin/v1/alert-deliveries/dlv_b/retry", headers=ws_admin)
    assert retry.status_code == 404


def test_invite_org_role_and_revocation_scope(client: TestClient) -> None:
    owner = _owner(client)
    ws_a = _workspace(client, "inv-a", owner)
    ws_b = _workspace(client, "inv-b", owner)
    ws_admin = _invite_session(
        client,
        owner,
        email="inv-admin@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_admin",
    )

    before = client.get("/admin/v1/invites", headers=owner).json()["invites"]
    denied = client.post(
        "/admin/v1/invites",
        headers=ws_admin,
        json={
            "email": "escalate@example.com",
            "workspace_id": ws_a["id"],
            "workspace_role": "workspace_viewer",
            "org_role": "viewer",
        },
    )
    assert denied.status_code == 403
    after = client.get("/admin/v1/invites", headers=owner).json()["invites"]
    assert len(after) == len(before)

    org_invite = client.post(
        "/admin/v1/invites",
        headers=owner,
        json={
            "email": "orgviewer@example.com",
            "workspace_id": ws_a["id"],
            "workspace_role": "workspace_viewer",
            "org_role": "viewer",
        },
    )
    assert org_invite.status_code == 201, org_invite.text
    org_invite_id = org_invite.json()["invite"]["id"]
    assert client.delete(f"/admin/v1/invites/{org_invite_id}", headers=ws_admin).status_code == 404

    other_invite = client.post(
        "/admin/v1/invites",
        headers=owner,
        json={
            "email": "other@example.com",
            "workspace_id": ws_b["id"],
            "workspace_role": "workspace_viewer",
        },
    )
    assert other_invite.status_code == 201
    other_id = other_invite.json()["invite"]["id"]
    assert client.delete(f"/admin/v1/invites/{other_id}", headers=ws_admin).status_code == 404

    own_invite = client.post(
        "/admin/v1/invites",
        headers=owner,
        json={
            "email": "own@example.com",
            "workspace_id": ws_a["id"],
            "workspace_role": "workspace_viewer",
        },
    )
    assert own_invite.status_code == 201
    own_id = own_invite.json()["invite"]["id"]
    assert client.delete(f"/admin/v1/invites/{own_id}", headers=ws_admin).status_code == 200


def test_workspace_scope_on_sessions_workspace_create_and_credentials(client: TestClient) -> None:
    owner = _owner(client)
    ws_a = _workspace(client, "scope-a", owner)
    ws_b = _workspace(client, "scope-b", owner)
    ws_admin = _invite_session(
        client,
        owner,
        email="scope-admin@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_admin",
    )
    b_viewer = _invite_session(
        client,
        owner,
        email="b-viewer@example.com",
        workspace_id=ws_b["id"],
        workspace_role="workspace_viewer",
    )

    # Workspace admins cannot create organisation workspaces.
    denied_ws = client.post(
        "/admin/v1/workspaces",
        headers=ws_admin,
        json={"slug": "squatted", "name": "Squatted"},
    )
    assert denied_ws.status_code == 403

    # Admin-key presets are narrowed to workspace-relevant scopes when scoped.
    narrowed = client.post(
        "/admin/v1/admin-keys",
        headers=owner,
        json={"name": "narrow-scoped", "preset": "credential-admin", "workspace_id": ws_a["id"]},
    )
    assert narrowed.status_code == 201, narrowed.text
    assert "credentials:write" not in narrowed.json()["admin_key"]["scopes"]
    assert "credentials:read" not in narrowed.json()["admin_key"]["scopes"]
    scoped = client.post(
        "/admin/v1/admin-keys",
        headers=owner,
        json={"name": "scoped-viewer", "preset": "viewer", "workspace_id": ws_a["id"]},
    )
    assert scoped.status_code == 201, scoped.text
    scoped_headers = {"Authorization": f"Bearer {scoped.json()['admin_key']['secret']}"}

    # Service-level session listing/revocation enforce workspace membership.
    service = ControlPlaneService()
    state = service._load()
    b_user = next(
        user for user in state["users"].values() if user["email"] == "b-viewer@example.com"
    )
    b_session = next(
        session for session in state["sessions"].values() if session["user_id"] == b_user["id"]
    )
    from opengateway.control_plane.principal import AdminPrincipal

    scoped_principal = AdminPrincipal(
        kind="admin_key",
        id="adm_scope_test",
        label="scope",
        scopes=ALL_SCOPES,
        session=False,
        workspace_id=ws_a["id"],
        preset="admin",
    )
    listed = service.list_sessions(allowed_workspace_ids={ws_a["id"]})
    assert all(item["user_id"] != b_user["id"] for item in listed["sessions"])
    with pytest.raises(PermissionDeniedError):
        service.revoke_session(scoped_principal, str(b_session["id"]))

    # A legacy workspace-scoped credential admin cannot touch global creds.
    from opengateway.control_plane.service import _hash_secret

    secret = "sk-admin-og-legacy-scoped-secret"
    state["admin_keys"]["adm_legacy_scope"] = {
        "id": "adm_legacy_scope",
        "name": "legacy",
        "preset": "credential-admin",
        "scopes": ["credentials:read", "credentials:write", "providers:read", "workspaces:read"],
        "workspace_id": ws_a["id"],
        "key_hash": _hash_secret(secret),
        "fingerprint": "sk-admin-og-...cret",
        "status": "active",
        "expires_at": None,
        "created_at": service._now_iso(),
        "updated_at": service._now_iso(),
        "created_by": "root",
        "revoked_at": None,
    }
    service.store.save(state)
    denied_creds = client.get(
        "/admin/v1/provider-credentials", headers={"Authorization": f"Bearer {secret}"}
    )
    assert denied_creds.status_code == 403

    # Workspace-scoped audit reads contain no other-workspace events.
    service._atomic(
        lambda doc: (
            service._audit(
                doc,
                None,
                "workspace.security.test",
                "workspace",
                ws_a["id"],
                details={"workspace_id": ws_a["id"]},
                workspace_id=ws_a["id"],
            ),
            service._audit(
                doc,
                None,
                "workspace.security.test",
                "workspace",
                ws_b["id"],
                details={"workspace_id": ws_b["id"]},
                workspace_id=ws_b["id"],
            ),
        )
    )
    events = client.get("/admin/v1/audit-events?limit=100", headers=scoped_headers)
    assert events.status_code == 200, events.text
    for event in events.json()["events"]:
        assert event.get("workspace_id") in {None, ws_a["id"]}
        assert event.get("workspace_id") != ws_b["id"]
    # Viewer session token exists for expiry; touch it so linters keep it used.
    assert b_viewer


def test_device_login_hardening_and_secret_at_rest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = client.post(
        "/admin/v1/device/codes", json={"client_name": "laptop", "preset": "operator"}
    ).json()
    service = ControlPlaneService()
    before = service._load()
    pending = client.post("/admin/v1/device/token", json={"device_code": start["device_code"]})
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"
    after = service._load()
    assert before == after
    rapid = client.post("/admin/v1/device/token", json={"device_code": start["device_code"]})
    assert rapid.status_code == 429
    assert rapid.headers["retry-after"] >= "1"

    approved = client.post(
        "/admin/v1/device/approve", headers=ROOT, json={"user_code": start["user_code"]}
    )
    assert approved.status_code == 200, approved.text
    raw = service.store.load()
    assert raw is not None
    dumped = json.dumps(raw, sort_keys=True)
    assert "sk-admin-og-" not in dumped
    record = next(
        item for item in raw["device_codes"].values() if item["user_code"] == start["user_code"]
    )
    assert "token_secret_enc" in record
    assert "token_secret" not in record
    key_record = raw["admin_keys"][record["admin_key_id"]]
    assert key_record["expires_at"] is not None

    token_response = client.post(
        "/admin/v1/device/token", json={"device_code": start["device_code"]}
    )
    assert token_response.status_code == 200
    assert token_response.json()["token"].startswith("sk-admin-og-")
    consumed_raw = service.store.load()
    consumed = next(
        item
        for item in consumed_raw["device_codes"].values()
        if item["user_code"] == start["user_code"]
    )
    assert consumed["status"] == "consumed"
    assert "token_secret_enc" not in consumed

    # Approved codes expire and are not redeemable after the approval TTL.
    second = client.post("/admin/v1/device/codes", json={"preset": "operator"}).json()
    approved2 = client.post(
        "/admin/v1/device/approve", headers=ROOT, json={"user_code": second["user_code"]}
    )
    assert approved2.status_code == 200
    state = service._load()
    for item in state["device_codes"].values():
        if item["user_code"] == second["user_code"]:
            item["approved_expires_at"] = "2000-01-01T00:00:00Z"
    service.store.save(state)
    expired_poll = client.post(
        "/admin/v1/device/token", json={"device_code": second["device_code"]}
    )
    assert expired_poll.status_code == 200
    assert expired_poll.json()["status"] == "expired"
    assert "token" not in expired_poll.json()

    # Requested admin preset cannot be approved via implicit "use requested".
    admin_req = client.post(
        "/admin/v1/device/codes", json={"client_name": "phish", "preset": "admin"}
    ).json()
    denied_implicit = client.post(
        "/admin/v1/device/approve", headers=ROOT, json={"user_code": admin_req["user_code"]}
    )
    assert denied_implicit.status_code == 400
    page = client.get(f"/admin/v1/device/verify?user_code={admin_req['user_code']}")
    assert page.status_code == 200
    assert "phish" in page.text
    assert "admin" in page.text
    assert "Use requested preset" not in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    explicit = client.post(
        "/admin/v1/device/approve",
        headers=ROOT,
        json={"user_code": admin_req["user_code"], "preset": "operator"},
    )
    assert explicit.status_code == 200

    # Workspace-only sessions cannot deny device login.
    owner = _owner(client)
    ws = _workspace(client, "device-ws", owner)
    viewer = _invite_session(
        client, owner, email="device-viewer@example.com", workspace_id=ws["id"]
    )
    third = client.post("/admin/v1/device/codes", json={}).json()
    denied = client.post(
        "/admin/v1/device/deny", headers=viewer, json={"user_code": third["user_code"]}
    )
    assert denied.status_code == 403

    # Device code creation is rate limited per source; expired/denied codes are pruned.
    from opengateway.control_plane import service as service_module

    monkeypatch.setattr(service_module, "_DEVICE_CREATE_MAX_PER_WINDOW", 2)
    reset = service_module.reset_device_rate_limits()
    assert reset is None
    for _ in range(2):
        assert client.post("/admin/v1/device/codes", json={}).status_code == 201
    limited = client.post("/admin/v1/device/codes", json={})
    assert limited.status_code == 429


def test_sqlite_permissions_and_no_plaintext_channel_secrets(
    client: TestClient, tmp_path: Path
) -> None:
    _workspace(client, "perm-ws")
    secret_url = "https://hooks.slack.com/services/PERM/SECRET/TOKEN"
    created = client.post(
        "/admin/v1/alert-channels",
        headers=ROOT,
        json={
            "name": "perm-slack",
            "kind": "slack",
            "config": {"webhook_url": secret_url, "nested": {"password": "nested-password"}},
        },
    )
    assert created.status_code == 201, created.text
    from opengateway.traces import record_trace

    record_trace(
        {
            "request_id": "perm-trace",
            "started_at": time.time(),
            "created_at": time.time(),
            "outcome": "success",
            "status_code": 200,
        },
        export=False,
    )
    from opengateway.audit import record_audit_event

    record_audit_event("root", "test", "perm")

    opengateway_dir = Path.cwd() / ".opengateway"
    assert opengateway_dir.exists()
    assert stat.S_IMODE(opengateway_dir.stat().st_mode) == 0o700
    sqlite_files = list(opengateway_dir.glob("*.sqlite3*"))
    assert sqlite_files
    for file_path in sqlite_files:
        assert stat.S_IMODE(file_path.stat().st_mode) == 0o600, file_path

    budgets_db = opengateway_dir / "budgets.sqlite3"
    with sqlite3.connect(str(budgets_db)) as conn:
        row = conn.execute(
            "SELECT config FROM governance_alert_channels WHERE name = 'perm-slack'"
        ).fetchone()
    assert row is not None
    assert secret_url not in row[0]
    assert "PERM/SECRET/TOKEN" not in row[0]
    assert "nested-password" not in row[0]
    # Reading through the store still returns the decrypted config for delivery.
    channel = get_store().get_channel(created.json()["channel"]["id"])
    assert channel is not None
    assert channel["config"]["webhook_url"] == secret_url


def test_retention_sweeps_work_without_writes_and_toggle_is_persistent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TRACE_DB_PATH", str(tmp_path / "traces.sqlite3"))
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "audit.sqlite3"))
    monkeypatch.setenv("TRACE_RETENTION_DAYS", "1")
    monkeypatch.setenv("AUDIT_RETENTION_DAYS", "1")
    monkeypatch.setenv("TRACE_RECORDING_REFRESH_SECONDS", "0")
    get_settings.cache_clear()
    reset_trace_store_cache()
    reset_audit_store_cache()
    reset_observability_state()
    reset_audit_state()

    now = 2_000_000_000.0
    trace_store = get_trace_store()
    trace_store.insert(
        {
            "request_id": "ancient-trace",
            "started_at": now - 3 * 86400,
            "created_at": now - 3 * 86400,
            "outcome": "success",
        }
    )
    audit_store = SQLiteAuditStore(str(tmp_path / "audit.sqlite3"))
    audit_store.insert(
        {
            "created_at": now - 3 * 86400,
            "timestamp": "2000-01-01T00:00:00+00:00",
            "actor": "root",
            "action": "old",
            "target": "old",
        }
    )
    audit_store.close()

    result = run_retention_sweep(now=now)
    assert result["traces"] >= 1
    assert result["audit"] >= 1
    assert get_trace("ancient-trace") is None

    # Old rows are also hidden on read even before the next sweep.
    trace_store.insert(
        {
            "request_id": "ancient-read",
            "started_at": time.time() - 5 * 86400,
            "created_at": time.time() - 5 * 86400,
            "outcome": "success",
        }
    )
    assert get_trace("ancient-read") is None

    # Persisted toggle survives process-local state reset (other replicas).
    assert recording_enabled(get_settings()) is True
    assert set_runtime_recording(False)
    assert trace_store.get_runtime_flag("recording") == "false"
    reset_observability_state()
    assert recording_enabled(get_settings()) is False


def test_cli_masking_covers_tokens_and_reveal_is_scoped() -> None:
    from opengateway.cli.masking import mask_data

    scim = "scim_" + "a" * 40
    invite = "inv_" + "b" * 32
    data = {
        "message": f"use {scim} and {invite} at https://x.test/{scim}",
        "scimToken": "opaque-camel-value",
        "nested": {"authorization": "Bearer raw-value-12345678"},
        "usage": {"total_tokens": 42},
    }
    masked = mask_data(data)
    dumped = json.dumps(masked)
    assert scim not in dumped
    assert invite not in dumped
    assert "opaque-camel-value" not in dumped
    assert "raw-value-12345678" not in dumped
    assert masked["usage"]["total_tokens"] == 42

    envelope = {
        "data": {
            "key": {"secret": "sk-og-real-secret-value", "token": "extra-secret"},
        }
    }
    revealed = mask_data(envelope, reveal_secret_fields=True)
    assert revealed["data"]["key"]["secret"] == "sk-og-real-secret-value"
    assert revealed["data"]["key"]["token"] == "***"

    arbitrary = {"data": {"other": {"secret": "not-allowlisted"}}}
    assert mask_data(arbitrary, reveal_secret_fields=True)["data"]["other"]["secret"] == "***"


def test_cli_profile_permissions_tightened_on_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opengateway.cli.profile import Profile, config_dir, get_profile, save_profile

    monkeypatch.setenv("OG_CONFIG_DIR", str(tmp_path / "cfg"))
    save_profile(
        Profile(name="default", base_url="https://gateway.example", token="sess_abcdefgh12345678")
    )
    creds = config_dir() / "credentials.json"
    os.chmod(creds, 0o644)
    os.chmod(config_dir(), 0o755)
    profile = get_profile("default")
    assert profile.token == "sess_abcdefgh12345678"
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir().stat().st_mode) == 0o700


def test_cli_base_url_path_prefix_is_preserved() -> None:
    import httpx

    from opengateway.cli.client import ApiClient

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    client = ApiClient(
        "https://gateway.example/prefix/",
        token="sk-test",
        transport=httpx.MockTransport(handler),
    )
    try:
        result = client.request("GET", "/admin/v1/workspaces")
    finally:
        client.close()
    assert result.status == 200
    assert seen == ["/prefix/admin/v1/workspaces"]
