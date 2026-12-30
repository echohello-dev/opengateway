"""Web dashboard routes, assets, access control and key-flow smoke tests (#143)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.credentials.crypto import generate_kek_file
from opengateway.main import app
from opengateway.mojo_bridge import handle_dashboard_request
from opengateway.traces import record_trace

ROOT_KEY = "sk-root-dashboard-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    return TestClient(app)


def _bootstrap(client: TestClient, email: str = "owner@example.com") -> dict[str, str]:
    response = client.post(
        "/admin/v1/sessions",
        json={"email": email, "name": "Dashboard Owner", "ttl_hours": 12},
        headers=ROOT,
    )
    assert response.status_code == 201, response.text
    token = response.json()["session_token"]
    assert token.startswith("sess_")
    return {"X-OG-Session": token}


def _workspace(client: TestClient, headers: dict[str, str], slug: str) -> dict[str, Any]:
    response = client.post(
        "/admin/v1/workspaces",
        json={"slug": slug, "name": slug.title(), "purpose": "project"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _key(
    client: TestClient,
    headers: dict[str, str],
    workspace_id: str,
    **body: Any,
) -> dict[str, Any]:
    response = client.post(
        f"/admin/v1/workspaces/{workspace_id}/keys",
        json={"name": "test-key", **body},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["key"]


def _invite_session(
    client: TestClient,
    owner_headers: dict[str, str],
    *,
    email: str,
    workspace_id: str,
    workspace_role: str = "workspace_viewer",
) -> tuple[dict[str, str], dict[str, Any]]:
    invite = client.post(
        "/admin/v1/invites",
        json={
            "email": email,
            "name": "Invitee",
            "workspace_id": workspace_id,
            "workspace_role": workspace_role,
        },
        headers=owner_headers,
    )
    assert invite.status_code == 201, invite.text
    token = invite.json()["invite"]["token"]
    accepted = client.post(
        "/dashboard/api/invites/accept", json={"token": token, "name": "Invitee"}
    )
    assert accepted.status_code == 200, accepted.text
    payload = accepted.json()
    session_token = payload["session_token"]
    assert session_token.startswith("sess_")
    return {"X-OG-Session": session_token}, payload


# ── Assets and deployment surface ────────────────────────────────────────────


def test_dashboard_assets_are_versioned_and_served_with_security_headers(
    client: TestClient,
) -> None:
    index = client.get("/dashboard")
    assert index.status_code == 200
    assert index.headers["content-type"].startswith("text/html")
    assert "no-cache" in index.headers["cache-control"]
    assert "default-src 'self'" in index.headers["content-security-policy"]
    assert index.headers["x-content-type-options"] == "nosniff"
    assert "/dashboard/assets/app.js?v=0.1.0" in index.text
    assert "/dashboard/assets/styles.css?v=0.1.0" in index.text
    assert 'href="#main-content"' in index.text
    assert 'aria-live="polite"' in index.text
    assert "oauth" not in index.text.lower()

    script = client.get("/dashboard/assets/app.js?v=0.1.0")
    assert script.status_code == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert "immutable" in script.headers["cache-control"]
    assert "review_required" in script.text
    assert "X-OG-Session" in script.text

    css = client.get("/dashboard/assets/styles.css?v=0.1.0")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert ":focus-visible" in css.text
    assert ".skip-link" in css.text

    assert client.get("/dashboard/").status_code == 200
    assert client.get("/dashboard/assets/missing.js").status_code == 404
    assert client.get("/dashboard/assets/not-allowed.txt").status_code == 404
    assert client.get("/dashboard/assets/.hidden.js").status_code == 404
    assert client.get("/dashboard/assets/..%2F..%2Fmain.py").status_code == 404
    assert client.get("/dashboard/nope").status_code == 404


def test_dashboard_does_not_depend_on_external_assets(client: TestClient) -> None:
    html = client.get("/dashboard").text
    script = client.get("/dashboard/assets/app.js").text
    css = client.get("/dashboard/assets/styles.css").text
    combined = html + script + css
    assert "https://" not in combined
    assert "http://cdn" not in combined
    assert "unpkg" not in combined
    assert "jsdelivr" not in combined


def test_mojo_bridge_serves_dashboard_and_management_api(client: TestClient) -> None:
    index = handle_dashboard_request("GET", "/dashboard")
    assert index["status"] == 200
    assert index["raw"] is True
    assert "OpenGateway Dashboard" in index["body"]
    headers = {name.lower(): value for name, value in index["headers"]}
    assert headers["content-type"].startswith("text/html")

    asset = handle_dashboard_request("GET", "/dashboard/assets/styles.css?v=0.1.0")
    assert asset["status"] == 200
    asset_headers = {name.lower(): value for name, value in asset["headers"]}
    assert asset_headers["content-type"].startswith("text/css")

    created = handle_dashboard_request(
        "POST",
        "/admin/v1/sessions",
        json.dumps({"email": "mojo@example.com", "role": "owner"}),
        authorization=f"Bearer {ROOT_KEY}",
        content_type="application/json",
    )
    assert created["status"] == 201, created["body"]
    token = json.loads(created["body"])["session_token"]
    me = handle_dashboard_request(
        "GET",
        "/admin/v1/me",
        x_og_session=token,
    )
    assert me["status"] == 200, me["body"]
    payload = json.loads(me["body"])
    assert payload["principal"]["session"] is True
    assert payload["user"]["email"] == "mojo@example.com"


# ── Sessions, accounts and server-side scoping ───────────────────────────────


def test_me_endpoint_context_for_root_bootstrap_session(client: TestClient) -> None:
    assert client.get("/admin/v1/me").status_code == 401
    session = _bootstrap(client)
    workspace = _workspace(client, session, "alpha")
    me = client.get("/admin/v1/me", headers=session)
    assert me.status_code == 200, me.text
    payload = me.json()
    assert payload["principal"]["kind"] == "session"
    assert payload["principal"]["session"] is True
    assert payload["principal"]["org_roles"] == ["owner"]
    assert payload["org_wide"] is True
    assert payload["user"]["email"] == "owner@example.com"
    assert [item["id"] for item in payload["workspaces"]] == [workspace["id"]]
    assert "keys:write" in payload["principal"]["scopes"]
    assert "workspaces:write" in payload["principal"]["scopes"]


def test_invite_acceptance_creates_account_and_session_with_workspace_scope(
    client: TestClient,
) -> None:
    owner = _bootstrap(client)
    ws_a = _workspace(client, owner, "space-a")
    ws_b = _workspace(client, owner, "space-b")
    key_a = _key(client, owner, ws_a["id"], name="key-a")
    key_b = _key(client, owner, ws_b["id"], name="key-b")

    invitee, accepted = _invite_session(
        client, owner, email="viewer@example.com", workspace_id=ws_a["id"]
    )
    assert accepted["user"]["email"] == "viewer@example.com"
    assert {role["role"] for role in accepted["role_assignments"]} == {"workspace_viewer"}

    me = client.get("/admin/v1/me", headers=invitee)
    assert me.status_code == 200, me.text
    context = me.json()
    assert context["principal"]["session"] is True
    assert context["principal"]["org_roles"] == []
    assert context["org_wide"] is False
    assert [item["id"] for item in context["workspaces"]] == [ws_a["id"]]
    assert context["principal"]["workspace_roles"][ws_a["id"]] == ["workspace_viewer"]
    assert "keys:read" in context["principal"]["scopes"]
    assert "keys:write" not in context["principal"]["scopes"]

    # Workspace selector can only see/reach its own workspace.
    workspaces = client.get("/admin/v1/workspaces", headers=invitee).json()["workspaces"]
    assert [item["id"] for item in workspaces] == [ws_a["id"]]
    assert client.get(f"/admin/v1/workspaces/{ws_b['id']}", headers=invitee).status_code == 403

    keys = client.get("/admin/v1/keys", headers=invitee).json()["keys"]
    assert [item["id"] for item in keys] == [key_a["id"]]
    assert client.get(f"/admin/v1/keys/{key_b['id']}", headers=invitee).status_code == 403
    assert (
        client.get(f"/admin/v1/keys?workspace_id={ws_b['id']}", headers=invitee).status_code == 403
    )
    assert (
        client.post(
            f"/admin/v1/workspaces/{ws_a['id']}/keys",
            json={"name": "forbidden"},
            headers=invitee,
        ).status_code
        == 403
    )

    # Workspace viewer cannot read the org member roster at all.
    assert client.get("/admin/v1/role-assignments", headers=invitee).status_code == 403
    assert client.get("/admin/v1/users", headers=invitee).status_code == 403

    # A workspace admin can manage members, but only inside its workspace.
    ws_admin, _ = _invite_session(
        client,
        owner,
        email="ws-admin@example.com",
        workspace_id=ws_a["id"],
        workspace_role="workspace_admin",
    )
    assignments = client.get("/admin/v1/role-assignments", headers=ws_admin).json()[
        "role_assignments"
    ]
    assert assignments
    assert all(item.get("workspace_id") == ws_a["id"] for item in assignments)
    assert (
        client.get(
            f"/admin/v1/role-assignments?workspace_id={ws_b['id']}", headers=ws_admin
        ).status_code
        == 403
    )
    users = client.get("/admin/v1/users", headers=ws_admin).json()["users"]
    assert {user["email"] for user in users} == {"viewer@example.com", "ws-admin@example.com"}
    assert (
        client.post(
            f"/admin/v1/workspaces/{ws_b['id']}/keys",
            json={"name": "forbidden-admin"},
            headers=ws_admin,
        ).status_code
        == 403
    )
    created_own = client.post(
        f"/admin/v1/workspaces/{ws_a['id']}/keys",
        json={"name": "allowed-admin"},
        headers=ws_admin,
    )
    assert created_own.status_code == 201, created_own.text

    # Traces and models respect the workspace boundary.
    record_trace(
        {
            "request_id": "trace-a",
            "timestamp": "2026-12-31T00:00:00+00:00",
            "created_at": time.time(),
            "model": "model-a",
            "provider": "openai",
            "workspace": ws_a["id"],
            "outcome": "success",
            "status_code": 200,
        },
        export=False,
    )
    record_trace(
        {
            "request_id": "trace-b",
            "timestamp": "2026-12-31T00:00:01+00:00",
            "created_at": time.time() + 1,
            "model": "model-b",
            "provider": "openai",
            "workspace": ws_b["id"],
            "outcome": "success",
            "status_code": 200,
        },
        export=False,
    )
    traces = client.get("/observability/traces", headers=invitee).json()["traces"]
    assert [item["request_id"] for item in traces] == ["trace-a"]
    assert client.get("/observability/traces/trace-a", headers=invitee).status_code == 200
    assert client.get("/observability/traces/trace-b", headers=invitee).status_code == 403
    models = client.get(f"/admin/v1/models?workspace_id={ws_a['id']}", headers=invitee)
    assert models.status_code == 200
    assert (
        client.get(f"/admin/v1/models?workspace_id={ws_b['id']}", headers=invitee).status_code
        == 403
    )

    # Role-aware navigation/actions are enforced server-side, not just hidden.
    assert client.get("/admin/v1/authz", headers=invitee).status_code == 200
    assert client.get("/admin/v1/provider-credentials", headers=invitee).status_code == 403
    assert client.get("/admin/v1/audit-events", headers=invitee).status_code == 403
    assert (
        client.post("/admin/v1/strategies", json={"id": "denied"}, headers=invitee).status_code
        == 403
    )


def test_revoked_or_invalid_invite_cannot_create_session(client: TestClient) -> None:
    owner = _bootstrap(client)
    workspace = _workspace(client, owner, "invite-space")
    invite = client.post(
        "/admin/v1/invites",
        json={
            "email": "revoked@example.com",
            "workspace_id": workspace["id"],
            "workspace_role": "workspace_developer",
        },
        headers=owner,
    )
    assert invite.status_code == 201
    token = invite.json()["invite"]["token"]
    invite_id = invite.json()["invite"]["id"]
    assert client.delete(f"/admin/v1/invites/{invite_id}", headers=owner).status_code == 200
    denied = client.post("/dashboard/api/invites/accept", json={"token": token, "name": "Nope"})
    assert denied.status_code == 400
    assert denied.json()["error"]["code"] == "invalid_request"
    invalid = client.post("/dashboard/api/invites/accept", json={"token": "bad"})
    assert invalid.status_code == 401
    assert invalid.json()["error"]["code"] == "invalid_api_key"


# ── Quickstart flow: connect provider → create key → request → trace/cost ───


def test_quickstart_flow_end_to_end(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    kek_path = Path.cwd() / "kek.bin"
    generate_kek_file(kek_path)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "provider-credentials.json"))
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps(
            [
                {
                    "model": "local-writer",
                    "primary": "opengateway.providers.fake",
                    "input_price_per_1k": 1.0,
                    "output_price_per_1k": 2.0,
                }
            ]
        ),
    )
    get_settings.cache_clear()
    _register_fake_provider(
        ["hello"],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )

    session = _bootstrap(client)
    workspace = _workspace(client, session, "quickstart")

    # 1. Connect a provider credential through the dashboard session.
    saved = client.put(
        "/admin/v1/provider-credentials/OPENAI_API_KEY",
        json={"provider": "openai", "kind": "key", "value": "sk-provider-secret-value"},
        headers=session,
    )
    assert saved.status_code == 200, saved.text
    listed_creds = client.get("/admin/v1/provider-credentials", headers=session)
    assert listed_creds.status_code == 200
    assert "sk-provider-secret-value" not in listed_creds.text
    stored = {item["name"]: item for item in listed_creds.json()["credentials"]}
    assert stored["OPENAI_API_KEY"]["source"] == "store"

    # 2. Create an API key; the secret is returned once only.
    created = _key(client, session, workspace["id"], name="quickstart-key")
    secret = created["secret"]
    assert secret.startswith("sk-og-")
    listed_keys = client.get("/admin/v1/keys", headers=session)
    assert listed_keys.status_code == 200
    assert secret not in listed_keys.text
    assert "secret" not in listed_keys.json()["keys"][0]

    # 3. Send the first request and inspect the trace and cost.
    request_id = "req-dash-smoke-1"
    response = client.post(
        "/v1/chat/completions",
        json={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        headers={
            "Authorization": f"Bearer {secret}",
            "X-Request-Id": request_id,
            "X-OG-Project": "dashboard-quickstart",
            "X-OG-Tags": "dashboard-quickstart",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "hello"

    traces = client.get("/observability/traces?project=dashboard-quickstart", headers=session)
    assert traces.status_code == 200, traces.text
    assert traces.json()["count"] == 1
    summary = traces.json()["traces"][0]
    assert summary["request_id"] == request_id
    assert summary["workspace"] == workspace["id"]

    detail = client.get(f"/observability/traces/{request_id}", headers=session)
    assert detail.status_code == 200, detail.text
    trace = detail.json()
    assert trace["model"] == "local-writer"
    assert trace["provider"] == "fake"
    assert trace["outcome"] == "success"
    assert trace["total_tokens"] == 15
    assert trace["cost_usd"] == pytest.approx(10 / 1000 * 1.0 + 5 / 1000 * 2.0)
    assert trace["key_masked"] != secret
    assert trace["key_masked"].startswith("sk-og-")
    assert secret not in json.dumps(trace)


# ── Review-before-apply and sensitive actions ────────────────────────────────


def test_review_before_apply_flow_with_dashboard_session(client: TestClient) -> None:
    owner = _bootstrap(client)
    workspace = _workspace(client, owner, "review-space")
    ws_id = workspace["id"]
    key = _key(client, owner, ws_id, name="scoped", models=["model-a", "model-b"])

    review = client.put(
        f"/admin/v1/workspaces/{ws_id}/policy",
        json={"model_allowlist": ["model-a"], "rpm_limit": 10},
        headers=owner,
    )
    assert review.status_code == 409
    body = review.json()
    assert body["error"]["code"] == "review_required"
    assert body["review"]["keys_losing_models"][0]["key_id"] == key["id"]
    assert body["review"]["limits_lowered"][0]["field"] == "rpm_limit"
    digest = body["digest"]

    # Acknowledging the digest applies the change.
    applied = client.put(
        f"/admin/v1/workspaces/{ws_id}/policy",
        json={"model_allowlist": ["model-a"], "rpm_limit": 10, "acknowledge": digest},
        headers=owner,
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["policy"]["model_allowlist"] == ["model-a"]

    # Narrowing a key (access-reducing) also routes through review.
    key_review = client.patch(
        f"/admin/v1/keys/{key['id']}",
        json={"max_cost_usd": 5.0},
        headers=owner,
    )
    assert key_review.status_code == 409
    assert key_review.json()["error"]["code"] == "review_required"
    key_applied = client.patch(
        f"/admin/v1/keys/{key['id']}",
        json={"max_cost_usd": 5.0, "acknowledge": key_review.json()["digest"]},
        headers=owner,
    )
    assert key_applied.status_code == 200, key_applied.text


def test_sensitive_actions_require_session_and_secrets_are_redacted(client: TestClient) -> None:
    owner = _bootstrap(client)
    # Root key (not a dashboard session) cannot create admin keys.
    denied = client.post(
        "/admin/v1/admin-keys",
        json={"name": "root-created", "preset": "operator"},
        headers=ROOT,
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "session_required"

    created = client.post(
        "/admin/v1/admin-keys",
        json={"name": "ops", "preset": "operator"},
        headers=owner,
    )
    assert created.status_code == 201, created.text
    admin_key = created.json()["admin_key"]
    assert admin_key["secret"].startswith("sk-admin-og-")
    listed = client.get("/admin/v1/admin-keys", headers=owner)
    assert admin_key["secret"] not in listed.text
    assert "secret" not in listed.json()["admin_keys"][0]

    # Admin keys still cannot perform session-required operations.
    admin_headers = {"Authorization": f"Bearer {admin_key['secret']}"}
    assert (
        client.post(
            "/admin/v1/admin-keys",
            json={"name": "nested", "preset": "viewer"},
            headers=admin_headers,
        ).status_code
        == 403
    )
    me = client.get("/admin/v1/me", headers=admin_headers)
    assert me.status_code == 200
    assert me.json()["principal"]["session"] is False
    assert me.json()["principal"]["preset"] == "operator"

    # Alert delivery destinations are redacted after creation; secrets appear once.
    channel = client.post(
        "/admin/v1/alert-channels",
        json={
            "name": "ops-slack",
            "kind": "slack",
            "config": {"webhook_url": "https://hooks.slack.com/services/secret-webhook"},
            "recipient_role": "admin",
        },
        headers=owner,
    )
    assert channel.status_code == 201, channel.text
    assert "secret-webhook" not in channel.text
    assert channel.json()["channel"]["has_secrets"] is True
    channels = client.get("/admin/v1/alert-channels", headers=owner)
    assert channels.status_code == 200
    assert "secret-webhook" not in channels.text


# ── Routing, audit and provider endpoints with sessions ──────────────────────


def test_routing_models_audit_endpoints_work_with_dashboard_sessions(
    client: TestClient,
) -> None:
    owner = _bootstrap(client)
    workspace = _workspace(client, owner, "routing-space")
    models = client.get("/admin/v1/models", headers=owner)
    assert models.status_code == 200
    assert models.json()["models"]
    strategies = client.get("/admin/v1/strategies", headers=owner)
    assert strategies.status_code == 200
    assert strategies.json()["strategies"]
    routers = client.get("/admin/v1/routers", headers=owner)
    assert routers.status_code == 200
    assert routers.json()["routers"]
    assert client.get("/admin/v1/routers/og/cheapest/explain", headers=owner).status_code == 200

    audit_events = client.get("/admin/v1/audit-events", headers=owner)
    assert audit_events.status_code == 200
    actions = {event["action"] for event in audit_events.json()["events"]}
    assert {"session.create", "workspace.create"} <= actions
    runtime_audit = client.get("/admin/v1/audit", headers=owner)
    assert runtime_audit.status_code == 200

    # Workspace viewer can read routing but cannot mutate global routing config.
    viewer, _ = _invite_session(
        client,
        owner,
        email="routing-viewer@example.com",
        workspace_id=workspace["id"],
        workspace_role="workspace_viewer",
    )
    assert client.get("/admin/v1/models", headers=viewer).status_code == 200
    assert (
        client.post(
            "/admin/v1/routers",
            json={"id": "custom", "strategy": "og/cheapest", "members": ["gpt-4o-mini"]},
            headers=viewer,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/v1/strategies",
            json={"id": "custom-strategy"},
            headers=viewer,
        ).status_code
        == 403
    )
    assert client.get("/admin/v1/audit", headers=viewer).status_code == 403
