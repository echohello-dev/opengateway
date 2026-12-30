"""Review-before-apply workflow for access-reducing changes (#139)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from opengateway.main import app

ROOT = {"Authorization": "Bearer sk-root-change-me"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _workspace(client: TestClient, slug: str = "review-ws") -> dict[str, Any]:
    response = client.post(
        "/admin/v1/workspaces",
        json={"slug": slug, "name": slug.title()},
        headers=ROOT,
    )
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _session(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert response.status_code == 201
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


def _key(client: TestClient, workspace_id: str, **body: Any) -> dict[str, Any]:
    payload = {"name": "key", **body}
    response = client.post(f"/admin/v1/workspaces/{workspace_id}/keys", json=payload, headers=ROOT)
    assert response.status_code == 201, response.text
    return response.json()["key"]


def _policy_req(
    client: TestClient, workspace_id: str, payload: dict[str, Any], headers: dict[str, str] = ROOT
) -> Any:
    return client.put(f"/admin/v1/workspaces/{workspace_id}/policy", json=payload, headers=headers)


def test_restricting_models_returns_exact_review_and_applies_with_digest(
    client: TestClient,
) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    affected = _key(client, ws_id, name="affected", models=["model-a", "model-b"])
    unaffected = _key(client, ws_id, name="unaffected", models=["model-a"])
    revoked = _key(client, ws_id, name="revoked", models=["model-a", "model-b"])
    assert client.post(f"/admin/v1/keys/{revoked['id']}/revoke", headers=ROOT).status_code == 200
    other_ws = _workspace(client, "other-ws")["id"]
    _key(client, other_ws, name="other", models=["model-a", "model-b"])

    first = _policy_req(client, ws_id, {"model_allowlist": ["model-a", "model-b"]})
    # Broadening from unrestricted to an explicit superset is still a
    # restriction of the unrestricted state and requires acknowledgement.
    assert first.status_code == 409
    assert first.json()["error"]["code"] == "review_required"

    # Narrow the already-explicit allow-list; only the key that held model-b
    # should be listed.
    narrow = _policy_req(client, ws_id, {"model_allowlist": ["model-a"]})
    assert narrow.status_code == 409
    body = narrow.json()
    assert body["error"]["code"] == "review_required"
    assert body["review"]["keys_losing_models"] == [
        {
            "key_id": affected["id"],
            "name": "affected",
            "lost_models": ["model-b"],
        }
    ]
    assert affected["id"] not in {item["key_id"] for item in body["review"]["keys_suspended"]}
    assert unaffected["id"] not in {item["key_id"] for item in body["review"]["keys_losing_models"]}
    assert revoked["id"] not in {item["key_id"] for item in body["review"]["keys_losing_models"]}

    # Deterministic: same request without ack returns identical review+digest.
    repeat = _policy_req(client, ws_id, {"model_allowlist": ["model-a"]})
    assert repeat.status_code == 409
    assert repeat.json()["review"] == body["review"]
    assert repeat.json()["digest"] == body["digest"]

    # Still not applied.
    policy = client.get(f"/admin/v1/workspaces/{ws_id}/policy", headers=ROOT).json()["policy"]
    assert policy["model_allowlist"] is None

    applied = _policy_req(
        client, ws_id, {"model_allowlist": ["model-a"], "acknowledge": body["digest"]}
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["policy"]["model_allowlist"] == ["model-a"]

    # Key effective model list narrows at auth time.
    from opengateway.mojo_bridge.auth import _hash_key

    key_hash = _hash_key(affected["secret"])
    from opengateway.control_plane.service import get_control_plane_service

    info = get_control_plane_service().lookup_inference_key(key_hash)
    assert info is not None
    assert info["models"] == ["model-a"]


def test_stale_digest_is_rejected_and_dependencies_unchanged_until_ack(
    client: TestClient,
) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    _key(client, ws_id, name="one", models=["a", "b"])
    first = _policy_req(client, ws_id, {"model_allowlist": ["a"]})
    assert first.status_code == 409
    stale_digest = first.json()["digest"]

    # A new key changes the dependency set (and therefore the review digest).
    _key(client, ws_id, name="two", models=["b"])
    stale = _policy_req(client, ws_id, {"model_allowlist": ["a"], "acknowledge": stale_digest})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "review_required"
    assert stale.json()["digest"] != stale_digest
    policy = client.get(f"/admin/v1/workspaces/{ws_id}/policy", headers=ROOT).json()["policy"]
    assert policy["model_allowlist"] is None

    fresh = stale.json()["digest"]
    applied = _policy_req(client, ws_id, {"model_allowlist": ["a"], "acknowledge": fresh})
    assert applied.status_code == 200


def test_non_reducing_changes_apply_immediately(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    # Lowering from unrestricted requires review, then raising applies at once.
    first = _policy_req(client, ws_id, {"rpm_limit": 10})
    assert first.status_code == 409
    assert first.json()["review"]["limits_lowered"][0]["field"] == "rpm_limit"
    applied = _policy_req(client, ws_id, {"rpm_limit": 10, "acknowledge": first.json()["digest"]})
    assert applied.status_code == 200

    raised = _policy_req(client, ws_id, {"rpm_limit": 20})
    assert raised.status_code == 200
    cleared = _policy_req(client, ws_id, {"rpm_limit": None})
    assert cleared.status_code == 200
    assert cleared.json()["policy"]["rpm_limit"] is None

    # Removing a model allow-list restriction broadens access immediately.
    restrict = _policy_req(client, ws_id, {"model_allowlist": ["a"]})
    assert restrict.status_code == 409
    assert (
        _policy_req(
            client, ws_id, {"model_allowlist": ["a"], "acknowledge": restrict.json()["digest"]}
        ).status_code
        == 200
    )
    broaden = _policy_req(client, ws_id, {"model_allowlist": ["a", "b"]})
    assert broaden.status_code == 200
    unrestricted = _policy_req(client, ws_id, {"model_allowlist": None})
    assert unrestricted.status_code == 200


def test_budgets_and_limits_lowered_payload_and_providers_narrowed(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    first = _policy_req(
        client,
        ws_id,
        {
            "provider_allowlist": ["openai", "anthropic"],
            "max_budget": 100.0,
            "max_cost_usd": 5.0,
            "rpm_limit": 60,
            "tpm_limit": 1000,
        },
    )
    assert first.status_code == 409
    review = first.json()["review"]
    assert {item["field"] for item in review["budgets_lowered"]} == {
        "max_budget",
        "max_cost_usd",
    }
    assert {item["field"] for item in review["limits_lowered"]} == {"rpm_limit", "tpm_limit"}
    applied = _policy_req(
        client,
        ws_id,
        {
            "provider_allowlist": ["openai", "anthropic"],
            "max_budget": 100.0,
            "max_cost_usd": 5.0,
            "rpm_limit": 60,
            "tpm_limit": 1000,
            "acknowledge": first.json()["digest"],
        },
    )
    assert applied.status_code == 200

    narrowed = _policy_req(client, ws_id, {"provider_allowlist": ["openai"]})
    assert narrowed.status_code == 409
    assert narrowed.json()["review"]["providers_narrowed"] == ["anthropic"]
    narrow_ack = _policy_req(
        client,
        ws_id,
        {"provider_allowlist": ["openai"], "acknowledge": narrowed.json()["digest"]},
    )
    assert narrow_ack.status_code == 200
    lowered_req = {
        "max_budget": 50.0,
        "rpm_limit": 30,
        "max_cost_usd": 2.0,
        "tpm_limit": 500,
    }
    lowered_review = _policy_req(client, ws_id, lowered_req)
    assert lowered_review.status_code == 409
    assert (
        _policy_req(
            client, ws_id, {**lowered_req, "acknowledge": lowered_review.json()["digest"]}
        ).status_code
        == 200
    )
    assert (
        client.get(f"/admin/v1/workspaces/{ws_id}/policy", headers=ROOT).json()["policy"][
            "max_budget"
        ]
        == 50.0
    )


def test_key_limit_lifetime_model_shortening_requires_review(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    future = (datetime.now(UTC) + timedelta(days=90)).isoformat()
    key = _key(
        client,
        ws_id,
        models=["a", "b"],
        expires_at=future,
        max_budget=100.0,
        max_cost_usd=10.0,
        rpm_limit=60,
        tpm_limit=1000,
    )
    shorter = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    patch = client.patch(
        f"/admin/v1/keys/{key['id']}",
        json={
            "expires_at": shorter,
            "max_budget": 50.0,
            "max_cost_usd": 5.0,
            "rpm_limit": 30,
            "tpm_limit": 500,
            "models": ["a"],
        },
        headers=ROOT,
    )
    assert patch.status_code == 409
    review = patch.json()["review"]
    assert {item["field"] for item in review["limits_lowered"]} == {
        "rpm_limit",
        "tpm_limit",
        "expires_at",
    }
    assert {item["field"] for item in review["budgets_lowered"]} == {
        "max_budget",
        "max_cost_usd",
    }
    assert review["keys_losing_models"][0]["key_id"] == key["id"]
    # Not applied yet.
    current = client.get(f"/admin/v1/keys/{key['id']}", headers=ROOT).json()["key"]
    assert current["max_budget"] == 100.0

    ack = client.patch(
        f"/admin/v1/keys/{key['id']}",
        json={
            "expires_at": shorter,
            "max_budget": 50.0,
            "max_cost_usd": 5.0,
            "rpm_limit": 30,
            "tpm_limit": 500,
            "models": ["a"],
            "acknowledge": patch.json()["digest"],
        },
        headers=ROOT,
    )
    assert ack.status_code == 200, ack.text
    assert ack.json()["key"]["max_budget"] == 50.0
    assert ack.json()["key"]["models"] == ["a"]

    # Rotating with a shorter lifetime is gated too; plain rotation is not.
    shorter2 = (datetime.now(UTC) + timedelta(days=10)).isoformat()
    rotate_gated = client.post(
        f"/admin/v1/keys/{key['id']}/rotate", json={"expires_at": shorter2}, headers=ROOT
    )
    assert rotate_gated.status_code == 409
    assert rotate_gated.json()["review"]["limits_lowered"][0]["field"] == "expires_at"
    plain_rotate = client.post(f"/admin/v1/keys/{key['id']}/rotate", json={}, headers=ROOT)
    assert plain_rotate.status_code == 200


def test_key_lifetime_policy_remediation_clamp_bounded_and_reported(
    client: TestClient,
) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    long_expiry = (datetime.now(UTC) + timedelta(days=120)).isoformat()
    long_key = _key(client, ws_id, name="long", expires_at=long_expiry)
    no_expiry_key = _key(client, ws_id, name="forever")
    revoked = _key(client, ws_id, name="revoked", expires_at=long_expiry)
    assert client.post(f"/admin/v1/keys/{revoked['id']}/revoke", headers=ROOT).status_code == 200

    invalid_remediation = _policy_req(
        client,
        ws_id,
        {"max_key_lifetime_days": 30, "remediation": {"clamp_key_lifetime_days": 5}},
    )
    assert invalid_remediation.status_code == 400
    assert "1, 7 or 30" in invalid_remediation.json()["error"]["message"]

    review = _policy_req(
        client,
        ws_id,
        {"max_key_lifetime_days": 30, "remediation": {"clamp_key_lifetime_days": 7}},
    )
    assert review.status_code == 409
    payload = review.json()["review"]
    assert {item["key_id"] for item in payload["non_compliant_keys"]} == {
        long_key["id"],
        no_expiry_key["id"],
    }
    assert [item["field"] for item in payload["limits_lowered"]] == ["max_key_lifetime_days"]
    assert payload["remediation"]["clamp_key_lifetime_days"] == 7
    assert {item["key_id"] for item in payload["remediation"]["clamped_keys"]} == {
        long_key["id"],
        no_expiry_key["id"],
    }
    assert {opt["clamp_key_lifetime_days"] for opt in payload["remediation_options"]} == {
        1,
        7,
        30,
    }

    # Same without ack is deterministic.
    repeat = _policy_req(
        client,
        ws_id,
        {"max_key_lifetime_days": 30, "remediation": {"clamp_key_lifetime_days": 7}},
    )
    assert repeat.json()["review"] == payload
    assert repeat.json()["digest"] == review.json()["digest"]

    applied = _policy_req(
        client,
        ws_id,
        {
            "max_key_lifetime_days": 30,
            "remediation": {"clamp_key_lifetime_days": 7},
            "acknowledge": review.json()["digest"],
        },
    )
    assert applied.status_code == 200, applied.text
    effects = {item["key_id"]: item for item in applied.json()["remediation"]["effects"]}
    assert set(effects) == {long_key["id"], no_expiry_key["id"]}
    for key_id, effect in effects.items():
        key = client.get(f"/admin/v1/keys/{key_id}", headers=ROOT).json()["key"]
        assert key["expires_at"] == effect["to"]
        expiry = datetime.fromisoformat(key["expires_at"].replace("Z", "+00:00"))
        assert expiry < datetime.now(UTC) + timedelta(days=8)


def test_policy_export_yaml_and_dashboard_only_apply(client: TestClient) -> None:
    session = _session(client)
    workspace = _workspace(client)
    ws_id = workspace["id"]
    assert (
        _policy_req(
            client,
            ws_id,
            {"model_allowlist": ["a", "b"], "rpm_limit": 60},
        ).status_code
        == 409
    )
    # Apply initial policy via session (also not sensitive, but session is fine).
    init = _policy_req(
        client,
        ws_id,
        {"model_allowlist": ["a", "b"], "rpm_limit": 60},
        headers=session,
    )
    assert init.status_code == 409
    init_ack = _policy_req(
        client,
        ws_id,
        {
            "model_allowlist": ["a", "b"],
            "rpm_limit": 60,
            "acknowledge": init.json()["digest"],
        },
        headers=session,
    )
    assert init_ack.status_code == 200

    exported = client.get(f"/admin/v1/workspaces/{ws_id}/policy/export", headers=ROOT)
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("application/yaml")
    document = yaml.safe_load(exported.text)
    assert document["workspace"]["slug"] == "review-ws"
    assert document["policy"]["model_allowlist"] == ["a", "b"]

    # Admin key cannot apply policy files.
    admin_key = client.post(
        "/admin/v1/admin-keys",
        json={"name": "ops", "preset": "admin"},
        headers=session,
    ).json()["admin_key"]
    admin_headers = {"Authorization": f"Bearer {admin_key['secret']}"}
    denied = client.post(
        f"/admin/v1/workspaces/{ws_id}/policy/apply",
        json={"content": exported.text},
        headers=admin_headers,
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "session_required"

    # Root key also needs a dashboard session for policy-file apply.
    root_denied = client.post(
        f"/admin/v1/workspaces/{ws_id}/policy/apply",
        json={"content": exported.text},
        headers=ROOT,
    )
    assert root_denied.status_code == 403
    assert root_denied.json()["error"]["code"] == "session_required"

    # Applying an exported narrower policy goes through review with a session.
    document["policy"]["rpm_limit"] = 30
    narrowed = client.post(
        f"/admin/v1/workspaces/{ws_id}/policy/apply",
        json={"content": yaml.safe_dump(document, sort_keys=True)},
        headers=session,
    )
    assert narrowed.status_code == 409
    digest = narrowed.json()["digest"]
    applied = client.post(
        f"/admin/v1/workspaces/{ws_id}/policy/apply",
        json={
            "content": yaml.safe_dump(document, sort_keys=True),
            "acknowledge": digest,
        },
        headers=session,
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["policy"]["rpm_limit"] == 30


def test_workspace_pause_review_lists_exact_active_keys(client: TestClient) -> None:
    workspace = _workspace(client)
    ws_id = workspace["id"]
    active = _key(client, ws_id, name="active")
    other_workspace = _workspace(client, "other-pause")["id"]
    other_key = _key(client, other_workspace, name="other")
    paused = client.post(f"/admin/v1/workspaces/{ws_id}/pause", json={}, headers=ROOT)
    assert paused.status_code == 409
    assert [item["key_id"] for item in paused.json()["review"]["keys_suspended"]] == [active["id"]]
    assert other_key["id"] != active["id"]
    applied = client.post(
        f"/admin/v1/workspaces/{ws_id}/pause",
        json={"acknowledge": paused.json()["digest"]},
        headers=ROOT,
    )
    assert applied.status_code == 200
    # Resuming adds access and applies immediately.
    assert client.post(f"/admin/v1/workspaces/{ws_id}/resume", headers=ROOT).status_code == 200
