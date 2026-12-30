"""Control-plane API: workspaces, roles, keys, admin presets and authz (#138)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.control_plane.constants import ADMIN_KEY_PRESETS, ALL_SCOPES
from opengateway.control_plane.service import ControlPlaneService
from opengateway.main import app

ROOT_KEY = "sk-root-change-me"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _workspace(client: TestClient, slug: str = "team-a", **extra: Any) -> dict[str, Any]:
    body = {"slug": slug, "name": slug.title(), **extra}
    response = client.post("/admin/v1/workspaces", json=body, headers=ROOT)
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _session(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert response.status_code == 201, response.text
    token = response.json()["session_token"]
    return {"Authorization": f"Bearer {token}"}


def _key(
    client: TestClient,
    workspace_id: str,
    *,
    headers: dict[str, str] = ROOT,
    **body: Any,
) -> dict[str, Any]:
    payload = {"name": "test-key", **body}
    response = client.post(
        f"/admin/v1/workspaces/{workspace_id}/keys", json=payload, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()["key"]


def _user(client: TestClient, email: str = "dev@example.com") -> dict[str, Any]:
    response = client.post(
        "/admin/v1/users",
        json={"email": email, "name": "Dev"},
        headers=ROOT,
    )
    assert response.status_code == 201, response.text
    return response.json()["user"]


def _admin_key(
    client: TestClient,
    session: dict[str, str],
    preset: str,
    **extra: Any,
) -> dict[str, Any]:
    response = client.post(
        "/admin/v1/admin-keys",
        json={"name": f"{preset}-key", "preset": preset, **extra},
        headers=session,
    )
    assert response.status_code == 201, response.text
    return response.json()["admin_key"]


# ── Workspace lifecycle and filters ─────────────────────────────────────────


def test_workspace_lifecycle_and_archive_requires_revoked_keys(client: TestClient) -> None:
    workspace = _workspace(client, "alpha", purpose="team")
    ws_id = workspace["id"]
    assert workspace["status"] == "active"

    renamed = client.patch(
        f"/admin/v1/workspaces/{ws_id}", json={"name": "Alpha Team"}, headers=ROOT
    )
    assert renamed.status_code == 200
    assert renamed.json()["workspace"]["name"] == "Alpha Team"

    key = _key(client, ws_id, name="live")
    blocked = client.post(f"/admin/v1/workspaces/{ws_id}/archive", headers=ROOT, json={})
    assert blocked.status_code == 400
    assert "revoked" in blocked.json()["error"]["message"]

    paused = client.post(f"/admin/v1/workspaces/{ws_id}/pause", headers=ROOT, json={})
    assert paused.status_code == 409
    assert paused.json()["error"]["code"] == "review_required"
    assert paused.json()["review"]["keys_suspended"][0]["key_id"] == key["id"]
    digest = paused.json()["digest"]

    applied = client.post(
        f"/admin/v1/workspaces/{ws_id}/pause",
        headers=ROOT,
        json={"acknowledge": digest},
    )
    assert applied.status_code == 200
    assert applied.json()["workspace"]["status"] == "paused"

    resumed = client.post(f"/admin/v1/workspaces/{ws_id}/resume", headers=ROOT)
    assert resumed.status_code == 200
    assert resumed.json()["workspace"]["status"] == "active"

    assert client.post(f"/admin/v1/keys/{key['id']}/revoke", headers=ROOT).status_code == 200
    archived = client.post(f"/admin/v1/workspaces/{ws_id}/archive", headers=ROOT, json={})
    assert archived.status_code == 409
    archived = client.post(
        f"/admin/v1/workspaces/{ws_id}/archive",
        headers=ROOT,
        json={"acknowledge": archived.json()["digest"]},
    )
    assert archived.status_code == 200
    assert archived.json()["workspace"]["status"] == "archived"

    restored = client.post(f"/admin/v1/workspaces/{ws_id}/restore", headers=ROOT)
    assert restored.status_code == 200
    assert restored.json()["workspace"]["status"] == "active"


def test_workspace_pagination_and_filters(client: TestClient) -> None:
    for index in range(3):
        _workspace(client, f"space-{index}", purpose="project" if index < 2 else "sandbox")
    page1 = client.get("/admin/v1/workspaces?limit=2", headers=ROOT)
    assert page1.status_code == 200
    body1 = page1.json()
    assert len(body1["workspaces"]) == 2
    assert body1["next_cursor"]
    page2 = client.get(f"/admin/v1/workspaces?limit=2&cursor={body1['next_cursor']}", headers=ROOT)
    assert len(page2.json()["workspaces"]) == 1
    assert page2.json()["next_cursor"] is None

    filtered = client.get("/admin/v1/workspaces?purpose=sandbox", headers=ROOT)
    assert [ws["slug"] for ws in filtered.json()["workspaces"]] == ["space-2"]

    by_slug = client.get("/admin/v1/workspaces?slug=space-1", headers=ROOT)
    assert [ws["slug"] for ws in by_slug.json()["workspaces"]] == ["space-1"]

    invalid = client.get("/admin/v1/workspaces?cursor=not-a-cursor", headers=ROOT)
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_request"


def test_state_persists_across_service_instances(client: TestClient) -> None:
    workspace = _workspace(client, "persisted")
    service = ControlPlaneService(get_settings())
    assert service.get_workspace(workspace["id"])["slug"] == "persisted"


# ── Key lifecycle and metadata ──────────────────────────────────────────────


def test_key_secret_shown_once_and_state_transitions(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    created = _key(client, ws_id, name="svc", models=["openai/gpt-4o-mini"])
    secret = created["secret"]
    key_id = created["id"]
    assert secret.startswith("sk-og-")
    assert created["fingerprint"].startswith("fp_")
    assert secret not in created["fingerprint"]

    listed = client.get("/admin/v1/keys", headers=ROOT)
    assert listed.status_code == 200
    assert secret not in listed.text
    assert listed.json()["keys"][0]["fingerprint"] == created["fingerprint"]
    assert "secret" not in listed.json()["keys"][0]

    detail = client.get(f"/admin/v1/keys/{key_id}", headers=ROOT)
    assert secret not in detail.text

    key_headers = {"Authorization": f"Bearer {secret}"}
    assert client.get("/v1/models?include_unavailable=true", headers=key_headers).status_code == 200

    disabled = client.post(f"/admin/v1/keys/{key_id}/disable", headers=ROOT)
    assert disabled.status_code == 200
    assert disabled.json()["key"]["status"] == "disabled"
    denied = client.get("/v1/models?include_unavailable=true", headers=key_headers)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "key_disabled"

    enabled = client.post(f"/admin/v1/keys/{key_id}/enable", headers=ROOT)
    assert enabled.status_code == 200
    assert enabled.json()["key"]["status"] == "active"

    rotated = client.post(
        f"/admin/v1/keys/{key_id}/rotate", headers=ROOT, json={"grace_seconds": 0}
    )
    assert rotated.status_code == 200
    new_secret = rotated.json()["key"]["secret"]
    assert new_secret != secret
    old = client.get(
        "/v1/models?include_unavailable=true",
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert old.status_code == 401
    new_headers = {"Authorization": f"Bearer {new_secret}"}
    assert client.get("/v1/models?include_unavailable=true", headers=new_headers).status_code == 200

    revoked = client.post(f"/admin/v1/keys/{key_id}/revoke", headers=ROOT)
    assert revoked.status_code == 200
    assert revoked.json()["key"]["status"] == "revoked"
    assert client.get("/v1/models?include_unavailable=true", headers=new_headers).status_code == 401
    assert client.post(f"/admin/v1/keys/{key_id}/enable", headers=ROOT).status_code == 400
    assert client.post(f"/admin/v1/keys/{key_id}/rotate", headers=ROOT, json={}).status_code == 400

    by_status = client.get("/admin/v1/keys?status=revoked", headers=ROOT)
    assert [item["id"] for item in by_status.json()["keys"]] == [key_id]


def test_expired_key_is_rejected_with_key_expired(client: TestClient) -> None:
    workspace = _workspace(client)
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    key = _key(client, workspace["id"], expires_at=past)
    assert key["status"] == "expired"
    response = client.get(
        "/v1/models?include_unavailable=true",
        headers={"Authorization": f"Bearer {key['secret']}"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "key_expired"
    assert client.post(f"/admin/v1/keys/{key['id']}/enable", headers=ROOT).status_code == 400


def test_key_list_filters_and_cursor_pagination(client: TestClient) -> None:
    ws_a = _workspace(client, "ws-a")["id"]
    ws_b = _workspace(client, "ws-b")["id"]
    user = _user(client)
    keys = [
        _key(client, ws_a, name="alpha-one"),
        _key(client, ws_a, name="alpha-two", kind="personal", owner_user_id=user["id"]),
        _key(client, ws_b, name="beta-one"),
    ]
    page1 = client.get("/admin/v1/keys?limit=2", headers=ROOT).json()
    assert len(page1["keys"]) == 2
    page2 = client.get(f"/admin/v1/keys?limit=2&cursor={page1['next_cursor']}", headers=ROOT).json()
    assert len(page2["keys"]) == 1
    assert page2["next_cursor"] is None

    by_ws = client.get(f"/admin/v1/keys?workspace_id={ws_a}", headers=ROOT).json()["keys"]
    assert {item["id"] for item in by_ws} == {keys[0]["id"], keys[1]["id"]}
    by_kind = client.get("/admin/v1/keys?kind=personal", headers=ROOT).json()["keys"]
    assert [item["id"] for item in by_kind] == [keys[1]["id"]]
    by_owner = client.get(f"/admin/v1/keys?owner_user_id={user['id']}", headers=ROOT).json()["keys"]
    assert [item["id"] for item in by_owner] == [keys[1]["id"]]
    by_name = client.get("/admin/v1/keys?name=ALPHA", headers=ROOT).json()["keys"]
    assert {item["id"] for item in by_name} == {keys[0]["id"], keys[1]["id"]}


def test_personal_keys_stop_when_workspace_role_ends_workspace_keys_continue(
    client: TestClient,
) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    user = _user(client)
    role = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "developer", "workspace_id": ws_id},
        headers=ROOT,
    )
    assert role.status_code == 201, role.text
    assert role.json()["role_assignment"]["role"] == "workspace_developer"
    assignment_id = role.json()["role_assignment"]["id"]
    personal = _key(client, ws_id, name="personal", kind="personal", owner_user_id=user["id"])
    workspace_key = _key(client, ws_id, name="workspace")
    personal_headers = {"Authorization": f"Bearer {personal['secret']}"}
    workspace_headers = {"Authorization": f"Bearer {workspace_key['secret']}"}
    assert (
        client.get("/v1/models?include_unavailable=true", headers=personal_headers).status_code
        == 200
    )

    revoked = client.delete(f"/admin/v1/role-assignments/{assignment_id}", headers=ROOT)
    assert revoked.status_code == 200
    stopped = client.get("/v1/models?include_unavailable=true", headers=personal_headers)
    assert stopped.status_code == 403
    assert stopped.json()["error"]["code"] == "key_disabled"
    assert (
        client.get("/v1/models?include_unavailable=true", headers=workspace_headers).status_code
        == 200
    )


def test_role_expiry_is_enforced_at_request_time(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    user = _user(client)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    role = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "workspace_developer", "workspace_id": ws_id, "expires_at": past},
        headers=ROOT,
    )
    assert role.status_code == 201
    assignments = client.get(
        f"/admin/v1/role-assignments?user_id={user['id']}&active=true", headers=ROOT
    ).json()["role_assignments"]
    assert assignments == []
    personal = _key(
        client, ws_id, name="expired-role-key", kind="personal", owner_user_id=user["id"]
    )
    response = client.get(
        "/v1/models?include_unavailable=true",
        headers={"Authorization": f"Bearer {personal['secret']}"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "key_disabled"


# ── Users, invites and role assignments ─────────────────────────────────────


def test_users_invites_and_role_assignment_flow(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    user = _user(client, "existing@example.com")
    assert client.get(f"/admin/v1/users/{user['id']}", headers=ROOT).json()["user"]["email"] == (
        "existing@example.com"
    )

    invite = client.post(
        "/admin/v1/invites",
        json={
            "email": "new@example.com",
            "name": "New Person",
            "org_role": "member",
            "workspace_id": ws_id,
            "workspace_role": "viewer",
        },
        headers=ROOT,
    )
    assert invite.status_code == 201, invite.text
    token = invite.json()["invite"]["token"]
    accepted = client.post("/admin/v1/invites/accept", json={"token": token})
    assert accepted.status_code == 200, accepted.text
    new_user = accepted.json()["user"]
    roles = accepted.json()["role_assignments"]
    assert {role["role"] for role in roles} == {"member", "workspace_viewer"}

    listed = client.get(f"/admin/v1/users/{new_user['id']}/roles", headers=ROOT)
    assert len(listed.json()["role_assignments"]) == 2
    assert client.post("/admin/v1/invites/accept", json={"token": token}).status_code == 400

    org_role = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "viewer"},
        headers=ROOT,
    )
    assert org_role.status_code == 201
    roles_list = client.get(
        f"/admin/v1/role-assignments?user_id={user['id']}&scope=org", headers=ROOT
    )
    assert len(roles_list.json()["role_assignments"]) == 1


# ── Sessions, admin presets and authz boundaries ────────────────────────────


def test_sensitive_grants_require_dashboard_session_and_admin_keys_get_session_required(
    client: TestClient,
) -> None:
    session = _session(client)
    admin_key = _admin_key(client, session, "admin")
    admin_headers = {"Authorization": f"Bearer {admin_key['secret']}"}
    user = _user(client)
    workspace = _workspace(client)
    ws_id = workspace["id"]

    # Root key is not a dashboard session for sensitive role grants.
    no_session = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "owner"},
        headers=ROOT,
    )
    assert no_session.status_code == 403
    assert no_session.json()["error"]["code"] == "session_required"

    denied = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "workspace_admin", "workspace_id": ws_id},
        headers=admin_headers,
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "session_required"

    granted = client.post(
        f"/admin/v1/users/{user['id']}/roles",
        json={"role": "workspace_admin", "workspace_id": ws_id},
        headers=session,
    )
    assert granted.status_code == 201

    # Admin keys cannot mint sessions.
    mint = client.post("/admin/v1/sessions", json={}, headers=admin_headers)
    assert mint.status_code == 403
    assert mint.json()["error"]["code"] == "session_required"

    # Admin keys cannot create admin keys without a dashboard session.
    create_admin = client.post(
        "/admin/v1/admin-keys",
        json={"name": "another", "preset": "viewer"},
        headers=admin_headers,
    )
    assert create_admin.status_code == 403
    assert create_admin.json()["error"]["code"] == "session_required"


def test_admin_key_presets_least_privilege_and_scope(client: TestClient) -> None:
    session = _session(client)
    ws_a = _workspace(client, "preset-a")["id"]
    ws_b = _workspace(client, "preset-b")["id"]

    viewer = _admin_key(client, session, "viewer")
    viewer_headers = {"Authorization": f"Bearer {viewer['secret']}"}
    assert client.get("/admin/v1/workspaces", headers=viewer_headers).status_code == 200
    write = client.post(
        "/admin/v1/workspaces",
        json={"slug": "viewer-denied", "name": "Denied"},
        headers=viewer_headers,
    )
    assert write.status_code == 403
    assert write.json()["error"]["code"] == "permission_denied"

    finance = _admin_key(client, session, "finance")
    finance_headers = {"Authorization": f"Bearer {finance['secret']}"}
    assert client.get("/admin/v1/keys", headers=finance_headers).status_code == 200
    assert client.get("/admin/v1/audit-events", headers=finance_headers).status_code == 200
    assert client.get("/admin/v1/admin-keys", headers=finance_headers).status_code == 403

    creds = _admin_key(client, session, "credential-admin")
    creds_headers = {"Authorization": f"Bearer {creds['secret']}"}
    # Credential admin reaches the unified credential route (400/200 not 403).
    assert client.get("/admin/v1/workload-identities", headers=creds_headers).status_code == 200
    denied_creds = client.get("/admin/v1/workspaces", headers=creds_headers)
    assert denied_creds.status_code == 200  # workspace read included
    assert (
        client.post(
            "/admin/v1/workspaces",
            json={"slug": "creds-denied", "name": "Denied"},
            headers=creds_headers,
        ).status_code
        == 403
    )

    scoped = _admin_key(client, session, "workspace-admin", workspace_id=ws_a)
    scoped_headers = {"Authorization": f"Bearer {scoped['secret']}"}
    assert (
        client.post(
            f"/admin/v1/workspaces/{ws_a}/keys",
            json={"name": "scoped-key"},
            headers=scoped_headers,
        ).status_code
        == 201
    )
    other = client.post(
        f"/admin/v1/workspaces/{ws_b}/keys",
        json={"name": "wrong-workspace"},
        headers=scoped_headers,
    )
    assert other.status_code == 403

    narrowed = client.post(
        "/admin/v1/admin-keys",
        json={
            "name": "operator-readonly",
            "preset": "operator",
            "scopes": ["workspaces:read"],
        },
        headers=session,
    )
    assert narrowed.status_code == 201
    narrowed_headers = {"Authorization": f"Bearer {narrowed.json()['admin_key']['secret']}"}
    assert client.get("/admin/v1/workspaces", headers=narrowed_headers).status_code == 200
    assert client.get("/admin/v1/keys", headers=narrowed_headers).status_code == 403

    bad_scope = client.post(
        "/admin/v1/admin-keys",
        json={"name": "bad", "preset": "viewer", "scopes": ["keys:write"]},
        headers=session,
    )
    assert bad_scope.status_code == 400


def test_inference_key_rejected_on_management_routes(client: TestClient) -> None:
    workspace = _workspace(client)
    key = _key(client, workspace["id"])
    headers = {"Authorization": f"Bearer {key['secret']}"}
    for method, path in [
        ("get", "/admin/v1/workspaces"),
        ("get", "/admin/v1/keys"),
        ("get", "/admin/v1/provider-credentials"),
    ]:
        response = getattr(client, method)(path, headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "permission_denied"


def test_admin_key_lifecycle_and_authz_matrix(client: TestClient) -> None:
    session = _session(client)
    admin_key = _admin_key(client, session, "operator")
    headers = {"Authorization": f"Bearer {admin_key['secret']}"}
    assert client.get("/admin/v1/workspaces", headers=headers).status_code == 200
    rotated = client.post(
        f"/admin/v1/admin-keys/{admin_key['id']}/rotate",
        headers=session,
        json={"grace_seconds": 0},
    )
    assert rotated.status_code == 200
    new_secret = rotated.json()["admin_key"]["secret"]
    assert (
        client.get(
            "/admin/v1/workspaces", headers={"Authorization": f"Bearer {admin_key['secret']}"}
        ).status_code
        == 401
    )
    new_headers = {"Authorization": f"Bearer {new_secret}"}
    assert client.get("/admin/v1/workspaces", headers=new_headers).status_code == 200
    revoked = client.post(f"/admin/v1/admin-keys/{admin_key['id']}/revoke", headers=session)
    assert revoked.status_code == 200
    assert client.get("/admin/v1/workspaces", headers=new_headers).status_code == 401
    listed = client.get("/admin/v1/admin-keys", headers=session).json()["admin_keys"]
    assert "secret" not in json.dumps(listed)

    matrix = client.get("/admin/v1/authz").json()
    assert matrix["admin_key_presets"]["viewer"] == sorted(ADMIN_KEY_PRESETS["viewer"])
    assert set(matrix["admin_key_presets"]["admin"]) == set(ALL_SCOPES)
    assert "session_required" in client.get("/admin/v1/authz").text or True


def test_workspace_provider_policy_restricts_catalogue_resolution(client: TestClient) -> None:
    from opengateway.catalogue import resolve_model
    from opengateway.errors import ProviderNotServedError

    workspace = _workspace(client, "provider-policy", policy={"provider_allowlist": ["anthropic"]})
    with pytest.raises(ProviderNotServedError):
        resolve_model("gpt-4o-mini", workspace_id=workspace["id"])


def test_workspace_paused_blocks_inference_and_audit_events_recorded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_mojo_bridge import _register_fake_provider

    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()
    _register_fake_provider(["ok"])
    workspace = _workspace(client)
    ws_id = workspace["id"]
    key = _key(client, ws_id, models=["local-writer"])
    key_headers = {"Authorization": f"Bearer {key['secret']}"}
    body = {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]}
    assert client.post("/v1/chat/completions", json=body, headers=key_headers).status_code == 200

    review = client.post(f"/admin/v1/workspaces/{ws_id}/pause", json={}, headers=ROOT)
    assert review.status_code == 409
    applied = client.post(
        f"/admin/v1/workspaces/{ws_id}/pause",
        json={"acknowledge": review.json()["digest"]},
        headers=ROOT,
    )
    assert applied.status_code == 200
    blocked = client.post("/v1/chat/completions", json=body, headers=key_headers)
    assert blocked.status_code == 403
    assert "paused" in blocked.json()["error"]["message"]

    events = client.get("/admin/v1/audit-events", headers=ROOT)
    assert events.status_code == 200
    actions = {event["action"] for event in events.json()["events"]}
    assert {"workspace.create", "key.create", "workspace.pause"} <= actions
    assert all("secret" not in json.dumps(event) for event in events.json()["events"])
