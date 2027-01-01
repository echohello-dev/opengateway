"""SCIM 2.0 tokens, Users, Groups, disable holds and conflicts (#140)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.main import app

ROOT = {"Authorization": "Bearer sk-root-change-me"}
USER_EXT = "urn:opengateway:params:scim:schemas:extension:user:1.0:User"
GROUP_EXT = "urn:opengateway:params:scim:schemas:extension:group:1.0:Group"


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _session(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


def _workspace(client: TestClient, slug: str = "scim-ws") -> dict[str, Any]:
    response = client.post(
        "/admin/v1/workspaces", json={"slug": slug, "name": slug.title()}, headers=ROOT
    )
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _scim_token(client: TestClient, session: dict[str, str]) -> dict[str, Any]:
    response = client.post("/admin/v1/scim-tokens", json={"name": "okta"}, headers=session)
    assert response.status_code == 201, response.text
    return response.json()["scim_token"]


def _scim_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_user(
    client: TestClient, token: str, email: str, *, external_id: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": email,
        "displayName": email.split("@")[0].title(),
        "emails": [{"value": email, "type": "work", "primary": True}],
        "name": {"givenName": "Test", "familyName": "User"},
        "active": True,
    }
    if external_id:
        payload["externalId"] = external_id
    response = client.post("/scim/v2/Users", json=payload, headers=_scim_headers(token))
    assert response.status_code == 201, response.text
    return response.json()


def test_scim_token_lifecycle_and_auth_boundary(client: TestClient) -> None:
    session = _session(client)
    # Root/admin keys are not dashboard sessions and cannot mint SCIM tokens.
    no_session = client.post("/admin/v1/scim-tokens", json={"name": "bad"}, headers=ROOT)
    assert no_session.status_code == 403
    assert no_session.json()["error"]["code"] == "session_required"

    created = _scim_token(client, session)
    token = created["token"]
    assert token.startswith("scim_")
    assert created["status"] == "active"

    listed = client.get("/admin/v1/scim-tokens", headers=ROOT)
    assert listed.status_code == 200
    assert token not in listed.text
    assert listed.json()["scim_tokens"][0]["id"] == created["id"]

    # Only SCIM tokens are accepted by /scim/v2.
    for headers in (ROOT, session, {}):
        denied = client.get("/scim/v2/Users", headers=headers)
        assert denied.status_code == 401
        assert denied.json()["code"] == "invalid_api_key"
    config = client.get("/scim/v2/ServiceProviderConfig", headers=_scim_headers(token))
    assert config.status_code == 200
    assert config.json()["patch"]["supported"] is True

    rotated = client.post(
        f"/admin/v1/scim-tokens/{created['id']}/rotate",
        headers=session,
        json={"grace_seconds": 0},
    )
    assert rotated.status_code == 200, rotated.text
    new_token = rotated.json()["scim_token"]["token"]
    assert new_token != token
    assert client.get("/scim/v2/Users", headers=_scim_headers(token)).status_code == 401
    assert client.get("/scim/v2/Users", headers=_scim_headers(new_token)).status_code == 200

    revoked = client.post(f"/admin/v1/scim-tokens/{created['id']}/revoke", headers=session)
    assert revoked.status_code == 200
    assert revoked.json()["scim_token"]["status"] == "revoked"
    assert client.get("/scim/v2/Users", headers=_scim_headers(new_token)).status_code == 401
    cannot_rotate = client.post(f"/admin/v1/scim-tokens/{created['id']}/rotate", headers=session)
    assert cannot_rotate.status_code == 400


def test_scim_user_create_update_disable_hold_and_reactivation(
    client: TestClient,
) -> None:
    session = _session(client)
    token = _scim_token(client, session)["token"]
    user = _create_user(client, token, "alice@example.com", external_id="ext-alice")
    user_id = user["id"]
    assert user["active"] is True
    assert user[USER_EXT]["managedBy"] == "scim"
    assert user["userName"] == "alice@example.com"

    filtered = client.get(
        '/scim/v2/Users?filter=userName eq "alice@example.com"',
        headers=_scim_headers(token),
    )
    assert filtered.status_code == 200
    assert filtered.json()["totalResults"] == 1

    # Disable creates a hold and disables the account.
    disabled = client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        },
        headers=_scim_headers(token),
    )
    assert disabled.status_code == 200, disabled.text
    body = disabled.json()
    assert body["active"] is False
    assert body[USER_EXT]["disableHold"]["active"] is True
    assert client.get(f"/admin/v1/users/{user_id}", headers=ROOT).json()["user"]["status"] == (
        "disabled"
    )

    # IdP re-activation does not clear the hold.
    reactivated = client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": "True"}]},
        headers=_scim_headers(token),
    )
    assert reactivated.status_code == 200, reactivated.text
    held = reactivated.json()
    assert held["active"] is False
    assert held[USER_EXT]["scimActive"] is True
    assert held[USER_EXT]["disableHold"]["active"] is True
    assert held[USER_EXT]["disableHold"]["reason"] == "scim_disable"

    holds = client.get("/admin/v1/disable-holds?active=true", headers=ROOT).json()
    assert [item["user_id"] for item in holds["disable_holds"]] == [user_id]

    # Root/admin key cannot release: needs a dashboard session.
    no_session = client.post(f"/admin/v1/users/{user_id}/disable-hold/release", headers=ROOT)
    assert no_session.status_code == 403
    assert no_session.json()["error"]["code"] == "session_required"

    released = client.post(f"/admin/v1/users/{user_id}/disable-hold/release", headers=session)
    assert released.status_code == 200, released.text
    assert released.json()["user"]["status"] == "active"
    fetched = client.get(f"/scim/v2/Users/{user_id}", headers=_scim_headers(token)).json()
    assert fetched["active"] is True
    assert fetched[USER_EXT]["disableHold"]["active"] is False

    # DELETE deactivates and holds, not hard delete.
    deleted = client.delete(f"/scim/v2/Users/{user_id}", headers=_scim_headers(token))
    assert deleted.status_code == 204
    after_delete = client.get(f"/scim/v2/Users/{user_id}", headers=_scim_headers(token))
    assert after_delete.status_code == 200
    assert after_delete.json()["active"] is False
    assert after_delete.json()[USER_EXT]["disableHold"]["active"] is True

    # PUT replace updates profile fields.
    replaced = client.put(
        f"/scim/v2/Users/{user_id}",
        json={
            "userName": "alice+new@example.com",
            "displayName": "Alice New",
            "externalId": "ext-alice-2",
            "emails": [{"value": "alice+new@example.com", "primary": True}],
            "active": False,
        },
        headers=_scim_headers(token),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["userName"] == "alice+new@example.com"
    assert replaced.json()["externalId"] == "ext-alice-2"


def test_scim_managed_user_conflicts_and_scim_uniqueness(client: TestClient) -> None:
    session = _session(client)
    token = _scim_token(client, session)["token"]
    manual = client.post(
        "/admin/v1/users",
        json={"email": "manual@example.com", "name": "Manual"},
        headers=ROOT,
    ).json()["user"]

    duplicate = client.post(
        "/scim/v2/Users",
        json={"userName": "manual@example.com", "active": True},
        headers=_scim_headers(token),
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "email_taken"

    scim_user = _create_user(client, token, "scim@example.com", external_id="ext-1")
    scim_id = scim_user["id"]

    # Manual rename/update of a SCIM-managed user is refused.
    rename = client.patch(f"/admin/v1/users/{scim_id}", json={"name": "Hacked"}, headers=ROOT)
    assert rename.status_code == 409
    assert rename.json()["error"]["code"] == "managed_by_scim"

    # Manual invite conflicts: SCIM-managed => managed_by_scim; existing
    # manual user => email_taken.
    invite_scim = client.post("/admin/v1/invites", json={"email": "scim@example.com"}, headers=ROOT)
    assert invite_scim.status_code == 409
    assert invite_scim.json()["error"]["code"] == "managed_by_scim"
    invite_manual = client.post(
        "/admin/v1/invites", json={"email": "manual@example.com"}, headers=ROOT
    )
    assert invite_manual.status_code == 409
    assert invite_manual.json()["error"]["code"] == "email_taken"

    # Manual users remain editable and invites for new emails work.
    renamed = client.patch(
        f"/admin/v1/users/{manual['id']}", json={"name": "Renamed"}, headers=ROOT
    )
    assert renamed.status_code == 200

    # SCIM duplicate email/externalId and userName rename conflict return 409.
    dup_ext = client.post(
        "/scim/v2/Users",
        json={"userName": "other@example.com", "externalId": "ext-1", "active": True},
        headers=_scim_headers(token),
    )
    assert dup_ext.status_code == 409
    assert dup_ext.json()["code"] == "email_taken"
    second = _create_user(client, token, "second@example.com")
    conflict = client.patch(
        f"/scim/v2/Users/{second['id']}",
        json={"Operations": [{"op": "replace", "path": "userName", "value": "scim@example.com"}]},
        headers=_scim_headers(token),
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "email_taken"


def test_scim_groups_role_mapping_membership_and_default_budget(
    client: TestClient,
) -> None:
    session = _session(client)
    token = _scim_token(client, session)["token"]
    workspace = _workspace(client)
    ws_id = workspace["id"]
    alice = _create_user(client, token, "alice@example.com")
    bob = _create_user(client, token, "bob@example.com")

    created = client.post(
        "/scim/v2/Groups",
        json={
            "schemas": [
                "urn:ietf:params:scim:schemas:core:2.0:Group",
                GROUP_EXT,
            ],
            "displayName": "Engineering",
            "externalId": "ext-group-1",
            "members": [{"value": alice["id"]}],
            GROUP_EXT: {
                "role": "developer",
                "workspaceId": ws_id,
                "defaultBudget": {"limit_usd": 10.0, "window": "month"},
            },
        },
        headers=_scim_headers(token),
    )
    assert created.status_code == 201, created.text
    group = created.json()
    group_id = group["id"]
    assert group["displayName"] == "Engineering"
    assert group[GROUP_EXT]["role"] == "workspace_developer"
    assert group[GROUP_EXT]["budgetId"] == f"bgt_scim_{group_id}"
    assert [member["value"] for member in group["members"]] == [alice["id"]]

    alice_roles = client.get(
        f"/admin/v1/role-assignments?user_id={alice['id']}&active=true", headers=ROOT
    ).json()["role_assignments"]
    assert [(role["scope"], role["role"], role["workspace_id"]) for role in alice_roles] == [
        ("workspace", "workspace_developer", ws_id)
    ]
    assert alice_roles[0]["created_by"] == f"scim_group:{group_id}"
    alice_groups = client.get(f"/admin/v1/users/{alice['id']}", headers=ROOT).json()["user"][
        "groups"
    ]
    assert "Engineering" in alice_groups and group_id in alice_groups

    budgets = client.get("/admin/v1/budgets", headers=ROOT)
    assert budgets.status_code == 200, budgets.text
    group_budgets = [item for item in budgets.json()["budgets"] if item["scope"] == "group"]
    assert [(item["id"], item["target"], item["limit_usd"]) for item in group_budgets] == [
        (f"bgt_scim_{group_id}", group_id, 10.0)
    ]

    # Patch membership: add Bob, remove Alice.
    patched = client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "Operations": [
                {"op": "add", "path": "members", "value": [{"value": bob["id"]}]},
                {"op": "remove", "path": "members", "value": [{"value": alice["id"]}]},
            ]
        },
        headers=_scim_headers(token),
    )
    assert patched.status_code == 200, patched.text
    assert [member["value"] for member in patched.json()["members"]] == [bob["id"]]
    alice_roles = client.get(
        f"/admin/v1/role-assignments?user_id={alice['id']}&active=true", headers=ROOT
    ).json()["role_assignments"]
    assert alice_roles == []
    bob_roles = client.get(
        f"/admin/v1/role-assignments?user_id={bob['id']}&active=true", headers=ROOT
    ).json()["role_assignments"]
    assert [role["role"] for role in bob_roles] == ["workspace_developer"]
    alice_user = client.get(f"/admin/v1/users/{alice['id']}", headers=ROOT).json()["user"]
    assert "Engineering" not in alice_user.get("groups", [])

    # PUT replaces group role mapping and budget.
    replaced = client.put(
        f"/scim/v2/Groups/{group_id}",
        json={
            "displayName": "Engineering",
            "members": [{"value": alice["id"]}, {"value": bob["id"]}],
            GROUP_EXT: {
                "role": "member",
                "defaultBudget": {"limit_usd": 25.0, "window": "total", "on_limit": "alert"},
            },
        },
        headers=_scim_headers(token),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()[GROUP_EXT]["role"] == "member"
    assert replaced.json()[GROUP_EXT]["workspaceId"] is None
    for user in (alice, bob):
        roles = client.get(
            f"/admin/v1/role-assignments?user_id={user['id']}&active=true", headers=ROOT
        ).json()["role_assignments"]
        assert [(role["scope"], role["role"]) for role in roles] == [("org", "member")]
    budgets = client.get("/admin/v1/budgets", headers=ROOT).json()["budgets"]
    group_budgets = [item for item in budgets if item["id"] == f"bgt_scim_{group_id}"]
    assert group_budgets[0]["limit_usd"] == 25.0
    assert group_budgets[0]["on_limit"] == "alert"

    # Unknown member rejects the patch.
    bad_member = client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "Operations": [{"op": "add", "path": "members", "value": [{"value": "usr_missing"}]}]
        },
        headers=_scim_headers(token),
    )
    assert bad_member.status_code == 400

    # Deleting the group removes roles, membership and the default budget.
    deleted = client.delete(f"/scim/v2/Groups/{group_id}", headers=_scim_headers(token))
    assert deleted.status_code == 204
    for user in (alice, bob):
        roles = client.get(
            f"/admin/v1/role-assignments?user_id={user['id']}&active=true", headers=ROOT
        ).json()["role_assignments"]
        assert roles == []
        groups = (
            client.get(f"/admin/v1/users/{user['id']}", headers=ROOT)
            .json()["user"]
            .get("groups", [])
        )
        assert "Engineering" not in groups
    budgets = client.get("/admin/v1/budgets", headers=ROOT).json()["budgets"]
    assert all(item["id"] != f"bgt_scim_{group_id}" for item in budgets)
