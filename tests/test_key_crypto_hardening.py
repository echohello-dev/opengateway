"""Regression tests for key/crypto hardening: AEAD, peppered hashing, rotation."""

from __future__ import annotations

import base64
import json
import string
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.control_plane import service as cp_service_mod
from opengateway.control_plane.service import get_control_plane_service
from opengateway.credentials.crypto import (
    CredentialDecryptionError,
    FileKekWrapper,
    _seal_legacy_v1,
    credential_context,
    decrypt_credential,
    encrypt_credential,
    generate_kek_file,
    is_legacy_envelope,
    reseal_credential,
)
from opengateway.credentials.service import CredentialService
from opengateway.credentials.store import (
    EncryptedFileCredentialStore,
    StoredCredentialRecord,
)
from opengateway.errors import InvalidApiKeyError
from opengateway.key_hashes import (
    hash_secret,
    hash_secret_with_pepper,
    legacy_hash_secret,
    secret_hash_candidates,
)
from opengateway.keys import generate_key, generate_test_key, is_valid_key_format
from opengateway.main import app

ROOT_KEY = "sk-root-change-me"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


def _workspace(client: TestClient, slug: str = "keyspace") -> dict[str, Any]:
    response = client.post(
        "/admin/v1/workspaces", json={"slug": slug, "name": slug.title()}, headers=ROOT
    )
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _key(client: TestClient, workspace_id: str, **body: Any) -> dict[str, Any]:
    response = client.post(
        f"/admin/v1/workspaces/{workspace_id}/keys",
        json={"name": "test-key", **body},
        headers=ROOT,
    )
    assert response.status_code == 201, response.text
    return response.json()["key"]


def _session(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


def _models(client: TestClient, secret: str) -> int:
    return client.get(
        "/v1/models?include_unavailable=true",
        headers={"Authorization": f"Bearer {secret}"},
    ).status_code


def _b64d(value: str) -> bytes:
    return base64.b64decode(value)


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode()


# ── Key generation / format (ADR-001) ───────────────────────────────────────


def test_key_generation_is_urlsafe_base64_256_bits() -> None:
    keys = {generate_key() for _ in range(8)}
    assert len(keys) == 8
    for key in keys:
        assert key.startswith("sk-og-")
        token = key[len("sk-og-") :]
        assert len(token) == 43
        assert set(token) <= set(string.ascii_letters + string.digits + "-_")
        assert is_valid_key_format(key)
    test_key = generate_test_key()
    assert test_key.startswith("sk-og-test-")
    assert len(test_key[len("sk-og-test-") :]) == 22
    # Legacy 32-character alphanumeric keys remain valid input during migration.
    assert is_valid_key_format("sk-og-" + "A1" * 16)
    assert not is_valid_key_format("sk-og-short")
    assert not is_valid_key_format("pk-og-" + "A" * 43)


# ── Peppered versioned HMAC hashing ─────────────────────────────────────────


def test_hmac_hash_is_versioned_and_supports_pepper_rotation_and_legacy_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERIFIER_ROOT", "verifier-root-current-" + "a" * 24)
    get_settings.cache_clear()
    digest = hash_secret("secret-token")
    assert digest.startswith("hmac-sha256:v1:")
    assert len(digest) == 96
    assert digest != legacy_hash_secret("secret-token")
    assert digest == hash_secret_with_pepper(
        "secret-token", ("verifier-root-current-" + "a" * 24).encode()
    )
    assert hash_secret_with_pepper("secret-token", b"another-pepper") != digest

    monkeypatch.setenv("VERIFIER_ROOT_PREVIOUS", "verifier-root-old-" + "b" * 28)
    get_settings.cache_clear()
    candidates = secret_hash_candidates("secret-token")
    assert candidates[0] == hash_secret("secret-token")
    assert (
        hash_secret_with_pepper("secret-token", ("verifier-root-old-" + "b" * 28).encode())
        in candidates
    )
    assert legacy_hash_secret("secret-token") in candidates

    monkeypatch.setenv("KEY_HASH_LEGACY_UNTIL", "2000-01-01T00:00:00Z")
    get_settings.cache_clear()
    assert legacy_hash_secret("secret-token") not in secret_hash_candidates("secret-token")


def test_control_plane_key_hash_is_peppered_and_legacy_keys_upgrade_on_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERIFIER_ROOT", "verifier-root-" + "z" * 20)
    get_settings.cache_clear()
    client = TestClient(app)
    workspace = _workspace(client)
    key = _key(client, workspace["id"])
    secret = key["secret"]
    service = get_control_plane_service()
    stored = service._load()["keys"][key["id"]]["key_hash"]
    assert stored.startswith("hmac-sha256:v1:")
    assert stored == hash_secret(secret, service.settings)
    assert service._load()["keys"][key["id"]]["fingerprint"].startswith("fp_")
    assert secret not in service._load()["keys"][key["id"]]["fingerprint"]

    def _downgrade(state: dict[str, Any]) -> None:
        state["keys"][key["id"]]["key_hash"] = legacy_hash_secret(secret)

    service._atomic(_downgrade)
    assert _models(client, secret) == 200
    upgraded = get_control_plane_service()._load()["keys"][key["id"]]["key_hash"]
    assert upgraded == hash_secret(secret, get_settings())

    # After the configured window legacy hashes are rejected.
    legacy_key = _key(client, workspace["id"], name="legacy")
    get_control_plane_service()._atomic(
        lambda state: state["keys"][legacy_key["id"]].__setitem__(
            "key_hash", legacy_hash_secret(legacy_key["secret"])
        )
    )
    monkeypatch.setenv("KEY_HASH_LEGACY_UNTIL", "2000-01-01T00:00:00Z")
    get_settings.cache_clear()
    assert _models(client, legacy_key["secret"]) == 401


def test_verifier_root_rotation_accepts_previous_hash_then_upgrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_root = "old-verifier-root-" + "a" * 32
    new_root = "new-verifier-root-" + "b" * 32
    monkeypatch.setenv("VERIFIER_ROOT", old_root)
    get_settings.cache_clear()
    client = TestClient(app)
    workspace = _workspace(client)
    key = _key(client, workspace["id"])
    old_hash = hash_secret(key["secret"], get_settings())
    assert old_hash.startswith("hmac-sha256:v1:")

    monkeypatch.setenv("VERIFIER_ROOT", new_root)
    monkeypatch.setenv("VERIFIER_ROOT_PREVIOUS", old_root)
    get_settings.cache_clear()
    assert _models(client, key["secret"]) == 200
    upgraded = get_control_plane_service()._load()["keys"][key["id"]]["key_hash"]
    assert upgraded == hash_secret(key["secret"], get_settings())
    assert upgraded != old_hash


def test_legacy_virtual_key_store_hash_verifies_and_upgrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.mojo_bridge.auth import authenticate_authorization
    from opengateway.mojo_bridge.db import VirtualKeyRecord

    monkeypatch.setenv("VERIFIER_ROOT", "verifier-root-" + "q" * 20)
    get_settings.cache_clear()
    tenant_key = "sk-og-tenant"
    legacy = legacy_hash_secret(tenant_key)
    upgrades: list[tuple[str, str, str]] = []

    class _LegacyStore:
        def __init__(self) -> None:
            self.records = {
                legacy: VirtualKeyRecord(
                    key_id="vk_legacy",
                    name="legacy",
                    is_admin=False,
                    models=None,
                    max_budget=None,
                    budget_used=0.0,
                )
            }

        def lookup(self, key_hash: str) -> Any:
            return self.records.get(key_hash)

        def record_usage(self, key_id: str, total_tokens: int) -> None:
            pass

        def update_key_hash(self, key_id: str, old_hash: str, new_hash: str) -> None:
            upgrades.append((key_id, old_hash, new_hash))
            self.records[new_hash] = self.records.pop(old_hash)

    store = _LegacyStore()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    result = authenticate_authorization(f"Bearer {tenant_key}")
    assert result.key_id == "vk_legacy"
    assert upgrades and upgrades[0][0] == "vk_legacy"
    assert upgrades[0][2].startswith("hmac-sha256:v1:")

    # A legacy hash is rejected once the verification window has elapsed.
    store2 = _LegacyStore()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store2)
    monkeypatch.setenv("KEY_HASH_LEGACY_UNTIL", "2000-01-01T00:00:00Z")
    get_settings.cache_clear()
    with pytest.raises(InvalidApiKeyError):
        authenticate_authorization(f"Bearer {tenant_key}")


# ── Credential envelope AEAD + migration ────────────────────────────────────


def test_aead_envelope_v2_roundtrip_unique_nonces_and_tamper_rejection() -> None:
    key_path = Path("aead-kek.bin")
    generate_kek_file(key_path)
    wrapper = FileKekWrapper(key_path)
    first = encrypt_credential(wrapper, "secret-one", credential_name="OPENAI_API_KEY")
    second = encrypt_credential(wrapper, "secret-two", credential_name="OPENAI_API_KEY")
    assert first["v"] == 2
    assert first["alg"] == "envelope-aes-256-gcm"
    assert first["sealed"]["v"] == 2
    assert first["sealed"]["alg"] == "aes-256-gcm"
    assert len(_b64d(first["sealed"]["nonce"])) == 12
    assert len(_b64d(first["sealed"]["tag"])) == 16
    assert first["sealed"]["nonce"] != second["sealed"]["nonce"]
    assert decrypt_credential(wrapper, first, credential_name="OPENAI_API_KEY") == "secret-one"

    # Tamper ciphertext, tag, nonce, and truncate/malformed envelopes.
    for field in ("ciphertext", "tag", "nonce"):
        tampered = json.loads(json.dumps(first))
        raw = bytearray(_b64d(tampered["sealed"][field]))
        raw[0] ^= 0xFF
        tampered["sealed"][field] = _b64e(bytes(raw))
        with pytest.raises(CredentialDecryptionError):
            decrypt_credential(wrapper, tampered, credential_name="OPENAI_API_KEY")
    truncated = json.loads(json.dumps(first))
    truncated["sealed"]["tag"] = _b64e(b"short")
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, truncated, credential_name="OPENAI_API_KEY")
    malformed = {"v": 2, "key_id": wrapper.key_id, "wrapped_key": first["wrapped_key"]}
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, malformed, credential_name="OPENAI_API_KEY")
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, first, credential_name="ANTHROPIC_API_KEY")
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, {"v": 99}, credential_name="OPENAI_API_KEY")

    other_path = Path("other-aead-kek.bin")
    generate_kek_file(other_path)
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(FileKekWrapper(other_path), first, credential_name="OPENAI_API_KEY")


def test_legacy_v1_envelope_decrypts_and_reseals_to_aead() -> None:
    key_path = Path("legacy-kek.bin")
    generate_kek_file(key_path)
    wrapper = FileKekWrapper(key_path)
    material = key_path.read_bytes()
    data_key = b"\x07" * 32
    context = credential_context("OPENAI_API_KEY", wrapper.key_id)
    legacy = {
        "v": 1,
        "alg": "envelope-hmac-sha256-ctr",
        "key_id": wrapper.key_id,
        "wrapped_key": {
            "wrap": "file-kek",
            "sealed": _seal_legacy_v1(material, data_key, context=context),
        },
        "sealed": _seal_legacy_v1(data_key, b"legacy-secret", context=context),
        "credential_name": "OPENAI_API_KEY",
    }
    assert is_legacy_envelope(legacy)
    assert decrypt_credential(wrapper, legacy, credential_name="OPENAI_API_KEY") == "legacy-secret"
    resealed = reseal_credential(wrapper, legacy, credential_name="OPENAI_API_KEY")
    assert resealed["v"] == 2
    assert not is_legacy_envelope(resealed)
    assert (
        decrypt_credential(wrapper, resealed, credential_name="OPENAI_API_KEY") == "legacy-secret"
    )


def test_credential_service_reseals_legacy_and_prev_kek_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    old_kek = Path("old-kek.bin")
    new_kek = Path("new-kek.bin")
    generate_kek_file(old_kek)
    generate_kek_file(new_kek)
    store_path = Path("provider-credentials.json")
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(store_path))
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(old_kek))
    get_settings.cache_clear()
    service = CredentialService(get_settings())
    service.save_credential(name="OPENAI_API_KEY", provider="openai", kind="key", value="sk-secret")
    payload = json.loads(store_path.read_text())
    envelope = payload["credentials"]["OPENAI_API_KEY"]["envelope"]
    assert envelope["v"] == 2

    # Build a legacy v1 record in the same store and verify it still decrypts.
    old_wrapper = FileKekWrapper(old_kek)
    material = old_kek.read_bytes()
    data_key = b"\x09" * 32
    ctx = credential_context("ANTHROPIC_API_KEY", old_wrapper.key_id)
    legacy_env = {
        "v": 1,
        "alg": "envelope-hmac-sha256-ctr",
        "key_id": old_wrapper.key_id,
        "wrapped_key": {
            "wrap": "file-kek",
            "sealed": _seal_legacy_v1(material, data_key, context=ctx),
        },
        "sealed": _seal_legacy_v1(
            data_key,
            json.dumps({"value": "sk-ant-legacy", "companion": {}}).encode(),
            context=ctx,
        ),
        "credential_name": "ANTHROPIC_API_KEY",
    }
    EncryptedFileCredentialStore(store_path).put_record(
        StoredCredentialRecord(
            name="ANTHROPIC_API_KEY",
            provider="anthropic",
            kind="key",
            envelope=legacy_env,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
    )
    assert service.resolve_credential("ANTHROPIC_API_KEY").value == "sk-ant-legacy"  # type: ignore[union-attr]

    # Rotate KEK: new primary + old previous; old envelopes still read.
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(new_kek))
    monkeypatch.setenv("CREDENTIAL_KEK_FILE_PREVIOUS", str(old_kek))
    get_settings.cache_clear()
    rotated_service = CredentialService(get_settings())
    assert rotated_service.resolve_credential("OPENAI_API_KEY").value == "sk-secret"  # type: ignore[union-attr]
    assert rotated_service.resolve_credential("ANTHROPIC_API_KEY").value == "sk-ant-legacy"  # type: ignore[union-attr]

    result = rotated_service.reseal_credentials()
    assert result["resealed"] == 2
    assert result["remaining_legacy"] == 0
    assert result["key_id"] == FileKekWrapper(new_kek).key_id
    saved = json.loads(store_path.read_text())["credentials"]
    assert saved["OPENAI_API_KEY"]["envelope"]["key_id"] == result["key_id"]
    assert saved["ANTHROPIC_API_KEY"]["envelope"]["key_id"] == result["key_id"]
    assert saved["ANTHROPIC_API_KEY"]["envelope"]["v"] == 2

    # Remove the old KEK config: records now decrypt with the new KEK alone.
    monkeypatch.delenv("CREDENTIAL_KEK_FILE_PREVIOUS")
    get_settings.cache_clear()
    final_service = CredentialService(get_settings())
    assert final_service.resolve_credential("OPENAI_API_KEY").value == "sk-secret"  # type: ignore[union-attr]
    assert final_service.resolve_credential("ANTHROPIC_API_KEY").value == "sk-ant-legacy"  # type: ignore[union-attr]
    assert final_service.reseal_credentials()["resealed"] == 0


def test_management_reseal_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    kek_path = Path("http-kek.bin")
    generate_kek_file(kek_path)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path("http-creds.json")))
    get_settings.cache_clear()
    client = TestClient(app)
    saved = client.put(
        "/admin/v1/provider-credentials/OPENAI_API_KEY",
        json={"provider": "openai", "value": "sk-http-secret"},
        headers=ROOT,
    )
    assert saved.status_code == 200, saved.text
    response = client.post(
        "/admin/v1/provider-credentials/reseal", json={"force": True}, headers=ROOT
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["resealed"] == 1
    assert body["remaining_legacy"] == 0
    assert "sk-http-secret" not in response.text


# ── Rotation overlap, expiry, revocation and scheduled rotation ─────────────


def test_key_rotation_grace_overlap_expiry_revocation_and_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(cp_service_mod, "_now", lambda: clock[0])
    client = TestClient(app)
    workspace = _workspace(client)
    key = _key(client, workspace["id"], name="rotate-me")
    old_secret = key["secret"]

    # Invalid grace windows fail closed.
    too_long = client.post(
        f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={"grace_seconds": 99999999}
    )
    assert too_long.status_code == 400
    negative = client.post(
        f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={"grace_seconds": -1}
    )
    assert negative.status_code == 400

    clock[0] += timedelta(seconds=1)
    rotated = client.post(
        f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={"grace_seconds": 300}
    )
    assert rotated.status_code == 200, rotated.text
    rotated_key = rotated.json()["key"]
    new_secret = rotated_key["secret"]
    assert new_secret != old_secret
    assert rotated_key["grace_expires_at"] is not None
    assert _models(client, old_secret) == 200
    assert _models(client, new_secret) == 200

    # After the grace window the old secret stops working, new one continues.
    clock[0] += timedelta(seconds=301)
    assert _models(client, old_secret) == 401
    assert _models(client, new_secret) == 200
    cleanup = client.post("/admin/v1/keys/cleanup-grace", headers=ROOT)
    assert cleanup.status_code == 200
    assert cleanup.json()["removed"] == 1

    # Immediate cutover is still available with grace_seconds=0.
    cut = client.post(f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={"grace_seconds": 0})
    third_secret = cut.json()["key"]["secret"]
    assert _models(client, new_secret) == 401
    assert _models(client, third_secret) == 200

    # Revocation terminates both the current and grace secrets.
    overlap = client.post(
        f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={"grace_seconds": 600}
    )
    fourth_secret = overlap.json()["key"]["secret"]
    assert _models(client, third_secret) == 200
    assert _models(client, fourth_secret) == 200
    assert client.post(f"/admin/v1/keys/{key['id']}/revoke", headers=ROOT).status_code == 200
    assert _models(client, third_secret) == 401
    assert _models(client, fourth_secret) == 401
    stored = get_control_plane_service()._load()["keys"][key["id"]]
    assert stored.get("previous_hashes") == []


def test_rotation_of_expired_key_is_explicit_revival_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(cp_service_mod, "_now", lambda: clock[0])
    client = TestClient(app)
    workspace = _workspace(client)
    key = _key(client, workspace["id"], expires_at="2026-01-01T11:00:00Z")
    assert key["status"] == "expired"
    denied = client.post(f"/admin/v1/keys/{key['id']}/rotate", headers=ROOT, json={})
    assert denied.status_code == 400
    revived = client.post(
        f"/admin/v1/keys/{key['id']}/rotate",
        headers=ROOT,
        json={"lifetime_days": 2, "grace_seconds": 0},
    )
    assert revived.status_code == 200, revived.text
    assert revived.json()["key"]["status"] == "active"
    assert _models(client, revived.json()["key"]["secret"]) == 200
    audits = [
        event
        for event in get_control_plane_service()._load()["audit"]
        if event["action"] == "key.rotate"
    ]
    assert audits[-1]["details"]["revived"] is True


def test_scheduled_rotation_due_endpoint_is_idempotent_and_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(cp_service_mod, "_now", lambda: clock[0])
    client = TestClient(app)
    workspace = _workspace(client)
    key = _key(
        client,
        workspace["id"],
        name="scheduled",
        auto_rotate=True,
        rotation_interval_days=1,
    )
    assert key["auto_rotate"] is True
    assert key["rotation_interval_days"] == 1
    assert key["next_rotation_at"] == "2026-01-02T12:00:00Z"
    old_secret = key["secret"]

    clock[0] += timedelta(hours=2)
    early = client.post("/admin/v1/keys/rotate-due", headers=ROOT)
    assert early.status_code == 200
    assert early.json()["count"] == 0

    clock[0] += timedelta(days=1)
    due = client.post("/admin/v1/keys/rotate-due", headers=ROOT)
    assert due.status_code == 200, due.text
    body = due.json()
    assert body["count"] == 1
    rotated = body["rotated"][0]
    assert rotated["id"] == key["id"]
    new_secret = rotated["secret"]
    assert new_secret != old_secret
    assert rotated["next_rotation_at"] == "2026-01-03T14:00:00Z"
    # Grace overlap means the previous secret is still valid right after rotation.
    assert _models(client, old_secret) == 200
    assert _models(client, new_secret) == 200
    # A second concurrent/retried scheduler call is a no-op.
    again = client.post("/admin/v1/keys/rotate-due", headers=ROOT)
    assert again.json()["count"] == 0
    audits = [
        event
        for event in get_control_plane_service()._load()["audit"]
        if event["action"] == "key.auto_rotate"
    ]
    assert len(audits) == 1


def test_admin_and_scim_rotation_grace_overlap_and_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    client = TestClient(app)
    session = _session(client)
    admin_key = client.post(
        "/admin/v1/admin-keys",
        json={"name": "admin", "preset": "operator"},
        headers=session,
    ).json()["admin_key"]
    old_admin = admin_key["secret"]
    rotated = client.post(
        f"/admin/v1/admin-keys/{admin_key['id']}/rotate",
        headers=session,
        json={"grace_seconds": 600},
    )
    assert rotated.status_code == 200, rotated.text
    new_admin = rotated.json()["admin_key"]["secret"]
    assert (
        client.get(
            "/admin/v1/workspaces", headers={"Authorization": f"Bearer {old_admin}"}
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/v1/workspaces", headers={"Authorization": f"Bearer {new_admin}"}
        ).status_code
        == 200
    )
    assert (
        client.post(f"/admin/v1/admin-keys/{admin_key['id']}/revoke", headers=session).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/v1/workspaces", headers={"Authorization": f"Bearer {old_admin}"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/admin/v1/workspaces", headers={"Authorization": f"Bearer {new_admin}"}
        ).status_code
        == 401
    )

    scim = client.post("/admin/v1/scim-tokens", json={"name": "scim"}, headers=session).json()[
        "scim_token"
    ]
    old_scim = scim["token"]
    scim_rotated = client.post(
        f"/admin/v1/scim-tokens/{scim['id']}/rotate",
        headers=session,
        json={"grace_seconds": 600},
    )
    assert scim_rotated.status_code == 200, scim_rotated.text
    new_scim = scim_rotated.json()["scim_token"]["token"]
    old_headers = {"Authorization": f"Bearer {old_scim}"}
    new_headers = {"Authorization": f"Bearer {new_scim}"}
    assert client.get("/scim/v2/Users", headers=old_headers).status_code == 200
    assert client.get("/scim/v2/Users", headers=new_headers).status_code == 200
    # Separate session token continues to work; revoke invalidates both SCIM secrets.
    assert (
        client.post(f"/admin/v1/scim-tokens/{scim['id']}/revoke", headers=session).status_code
        == 200
    )
    assert client.get("/scim/v2/Users", headers=old_headers).status_code == 401
    assert client.get("/scim/v2/Users", headers=new_headers).status_code == 401
