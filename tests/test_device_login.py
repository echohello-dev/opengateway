"""Server-side browser-approved device login endpoints (issue #144)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from opengateway.main import app

ROOT_KEY = "sk-root-change-me"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


def _client() -> TestClient:
    return TestClient(app)


def test_device_code_approval_poll_and_consume() -> None:
    client = _client()
    start = client.post(
        "/admin/v1/device/codes", json={"client_name": "test", "preset": "operator"}
    )
    assert start.status_code == 201, start.text
    created = start.json()
    assert created["user_code"].count("-") == 1
    assert created["device_code"]
    assert created["verification_uri"].endswith("/admin/v1/device/verify")
    assert created["user_code"] in created["verification_uri_complete"]

    page = client.get(f"/admin/v1/device/verify?user_code={created['user_code']}")
    assert page.status_code == 200
    assert created["user_code"] in page.text
    assert "device/approve" in page.text

    pending = client.post("/admin/v1/device/token", json={"device_code": created["device_code"]})
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"

    assert (
        client.post(
            "/admin/v1/device/approve", json={"user_code": created["user_code"]}
        ).status_code
        == 401
    )
    approved = client.post(
        "/admin/v1/device/approve",
        headers=ROOT,
        json={"user_code": created["user_code"].lower()},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["preset"] == "operator"
    assert "token" not in approved.json()

    token_response = client.post(
        "/admin/v1/device/token", json={"device_code": created["device_code"]}
    )
    assert token_response.status_code == 200
    token_data = token_response.json()
    assert token_data["status"] == "approved"
    token = token_data["token"]
    assert token.startswith("sk-admin-og-")
    assert token_data["admin_key"]["id"] == approved.json()["admin_key_id"]

    headers = {"Authorization": f"Bearer {token}"}
    workspaces = client.get("/admin/v1/workspaces", headers=headers)
    assert workspaces.status_code == 200
    # Operator scope excludes admin-key listing; sensitive admin actions stay denied.
    assert client.get("/admin/v1/admin-keys", headers=headers).status_code == 403

    # Token is returned once; polling again reports consumed and has no token.
    again = client.post("/admin/v1/device/token", json={"device_code": created["device_code"]})
    assert again.status_code == 200
    assert again.json()["status"] == "consumed"
    assert "token" not in again.json()

    # Audit trail records approval and admin key creation.
    events = client.get("/admin/v1/audit-events?limit=50", headers=ROOT).json()["events"]
    actions = {event["action"] for event in events}
    assert "device_code.approve" in actions
    assert "admin_key.create" in actions


def test_device_code_rejects_admin_key_approval_and_unknown_codes() -> None:
    client = _client()
    start = client.post("/admin/v1/device/codes", json={}).json()
    assertion = client.post("/admin/v1/sessions", headers=ROOT, json={"email": "owner@example.com"})
    assert assertion.status_code == 201
    session = {"Authorization": f"Bearer {assertion.json()['session_token']}"}
    admin = client.post(
        "/admin/v1/admin-keys",
        headers=session,
        json={"name": "ops", "preset": "operator"},
    )
    assert admin.status_code == 201
    admin_headers = {"Authorization": f"Bearer {admin.json()['admin_key']['secret']}"}
    denied = client.post(
        "/admin/v1/device/approve",
        headers=admin_headers,
        json={"user_code": start["user_code"]},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "session_required"

    # A dashboard session with owner/admin role can approve.
    okay = client.post(
        "/admin/v1/device/approve",
        headers=session,
        json={"user_code": start["user_code"], "preset": "viewer"},
    )
    assert okay.status_code == 200, okay.text
    assert okay.json()["preset"] == "viewer"

    unknown_approve = client.post(
        "/admin/v1/device/approve", headers=ROOT, json={"user_code": "AAAA-BBBB"}
    )
    assert unknown_approve.status_code == 404
    unknown_poll = client.post("/admin/v1/device/token", json={"device_code": "not-a-real-code"})
    assert unknown_poll.status_code == 404
    bad_preset = client.post("/admin/v1/device/codes", json={"preset": "nope"})
    assert bad_preset.status_code == 400


def test_device_code_deny_and_expiry() -> None:
    client = _client()
    start = client.post("/admin/v1/device/codes", json={}).json()
    denied = client.post(
        "/admin/v1/device/deny", headers=ROOT, json={"user_code": start["user_code"]}
    )
    assert denied.status_code == 200
    assert denied.json()["status"] == "denied"
    polled = client.post("/admin/v1/device/token", json={"device_code": start["device_code"]})
    assert polled.status_code == 200
    assert polled.json()["status"] == "denied"
    assert "token" not in polled.json()

    # Expired records are rejected on approval and reported on poll.
    from opengateway.control_plane.service import ControlPlaneService

    service = ControlPlaneService()
    fresh = client.post("/admin/v1/device/codes", json={}).json()
    state = service._load()
    for record in state["device_codes"].values():
        if record["user_code"] == fresh["user_code"]:
            record["expires_at"] = "2000-01-01T00:00:00Z"
    service.store.save(state)
    expired_approve = client.post(
        "/admin/v1/device/approve", headers=ROOT, json={"user_code": fresh["user_code"]}
    )
    assert expired_approve.status_code == 400
    expired_poll = client.post("/admin/v1/device/token", json={"device_code": fresh["device_code"]})
    assert expired_poll.status_code == 200
    assert expired_poll.json()["status"] == "expired"
