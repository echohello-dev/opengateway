"""Provider credential store: encryption, sources, management and dispatch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.credentials.crypto import (
    AwsKmsWrapper,
    CredentialConfigurationError,
    CredentialDecryptionError,
    generate_kek_file,
)
from opengateway.credentials.service import (
    CredentialService,
    CredentialValidationError,
    get_credential_service,
)
from opengateway.main import app
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.routing import chat_with_fallback
from opengateway.providers.base import ChatResponse

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


def _configure_store(monkeypatch: pytest.MonkeyPatch, kek_name: str = "kek.bin") -> Path:
    kek_path = Path.cwd() / kek_name
    generate_kek_file(kek_path)
    store_path = Path.cwd() / "provider-credentials.json"
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(store_path))
    get_settings.cache_clear()
    return store_path


def test_stored_credentials_survive_restart_only_with_matching_kek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = _configure_store(monkeypatch)
    service = get_credential_service()
    summary = service.save_credential(
        name="OPENAI_API_KEY",
        provider="openai",
        kind="key",
        value="sk-super-secret-value",
    )
    assert summary.source == "store"
    assert "sk-super-secret-value" not in json.dumps(summary.to_dict())
    assert "sk-super-secret-value" not in store_path.read_text()

    # Simulated restart: new service, same KEK and store file.
    restarted = get_credential_service()
    resolved = restarted.resolve_credential("OPENAI_API_KEY")
    assert resolved is not None
    assert resolved.value == "sk-super-secret-value"
    assert resolved.source == "store"

    # A different KEK cannot decrypt the persisted record.
    other_kek = Path.cwd() / "other-kek.bin"
    generate_kek_file(other_kek)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(other_kek))
    get_settings.cache_clear()
    with pytest.raises(CredentialDecryptionError):
        get_credential_service().resolve_credential("OPENAI_API_KEY")
    # Listing metadata still works without leaking values.
    listed = get_credential_service().list_credentials()
    openai = next(item for item in listed if item.name == "OPENAI_API_KEY")
    assert openai.source == "store"
    assert "sk-super-secret-value" not in repr(listed)


def test_listing_sources_store_environment_unset_and_store_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_store(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-secret-value")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()
    service = get_credential_service()
    by_name = {item.name: item for item in service.list_credentials()}
    assert by_name["OPENAI_API_KEY"].source == "environment"
    assert by_name["ANTHROPIC_API_KEY"].source == "unset"
    assert "env-secret-value" not in json.dumps(
        [item.to_dict() for item in service.list_credentials()]
    )
    assert service.resolve_credential("OPENAI_API_KEY").value == "env-secret-value"  # type: ignore[union-attr]

    service.save_credential(
        name="OPENAI_API_KEY", provider="openai", kind="key", value="store-secret"
    )
    assert service.resolve_credential("OPENAI_API_KEY").value == "store-secret"  # type: ignore[union-attr]
    by_name = {item.name: item for item in service.list_credentials()}
    assert by_name["OPENAI_API_KEY"].source == "store"

    assert service.delete_credential("OPENAI_API_KEY") is True
    assert service.resolve_credential("OPENAI_API_KEY").value == "env-secret-value"  # type: ignore[union-attr]
    by_name = {item.name: item for item in service.list_credentials()}
    assert by_name["OPENAI_API_KEY"].source == "environment"


def test_credential_kinds_and_companion_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_store(monkeypatch)
    service = get_credential_service()
    service.save_credential(name="OPENAI_API_KEY", provider="openai", value="sk-openai")
    service.save_credential(
        name="AWS_BEARER_TOKEN_BEDROCK",
        provider="bedrock",
        kind="bearer-token",
        value="bedrock-token",
    )
    service.save_credential(
        name="AWS_SESSION_TOKEN", provider="bedrock", kind="slot", value="session-token"
    )
    service.save_credential(
        name="OPENAI_API_KEY_SLOT_2",
        provider="openai",
        kind="slot",
        value="slot-key",
    )
    service.save_credential(
        name="AWS_REGION",
        provider="bedrock",
        kind="companion",
        value="us-east-1",
    )
    service.save_credential(
        name="OPENAI_API_KEY",
        provider="openai",
        kind="key",
        value="sk-openai",
        companion={"OPENAI_PROJECT_ID": "proj-123"},
    )
    kinds = {item.name: item.kind for item in service.list_credentials()}
    assert kinds["OPENAI_API_KEY"] == "key"
    assert kinds["AWS_BEARER_TOKEN_BEDROCK"] == "bearer-token"
    assert kinds["AWS_SESSION_TOKEN"] == "slot"
    assert kinds["OPENAI_API_KEY_SLOT_2"] == "slot"
    assert kinds["AWS_REGION"] == "companion"
    summary = service.get_credential("OPENAI_API_KEY")
    assert summary is not None
    assert summary.companion_keys == ("OPENAI_PROJECT_ID",)

    assert service.resolve_companion("bedrock", "AWS_REGION").value == "us-east-1"  # type: ignore[union-attr]
    assert (
        service.resolve_companion("openai", "OPENAI_PROJECT_ID").value == "proj-123"  # type: ignore[union-attr]
    )

    # Environment fallback for companion settings, with store winning.
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    get_settings.cache_clear()
    assert service.resolve_companion("bedrock", "AWS_REGION").value == "us-east-1"  # type: ignore[union-attr]
    service.delete_credential("AWS_REGION")
    assert service.resolve_companion("bedrock", "AWS_REGION").value == "us-west-2"  # type: ignore[union-attr]
    assert service.resolve_companion("bedrock", "AWS_REGION").source == "environment"  # type: ignore[union-attr]

    with pytest.raises(CredentialValidationError):
        service.save_credential(
            name="OPENAI_API_KEY", provider="openai", kind="slot", value="bad-kind"
        )
    with pytest.raises(CredentialValidationError):
        service.save_credential(name="lowercase", provider="openai", kind="key", value="x")
    with pytest.raises(CredentialValidationError):
        service.save_credential(name="OPENAI_API_KEY", provider="bogus", kind="key", value="x")
    with pytest.raises(CredentialValidationError):
        service.save_credential(
            name="OPENAI_API_KEY_SLOT_3",
            provider="openai",
            kind="key",
            value="",
        )
    with pytest.raises(CredentialValidationError):
        service.save_credential(
            name="OPENAI_API_KEY_SLOT_4",
            provider="openai",
            kind="key",
            value="x",
            companion={"": "bad"},
        )


def test_save_requires_kek_and_rejects_both_kek_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "creds.json"))
    get_settings.cache_clear()
    with pytest.raises(CredentialConfigurationError):
        get_credential_service().save_credential(
            name="OPENAI_API_KEY", provider="openai", kind="key", value="sk-x"
        )
    kek_path = Path.cwd() / "kek.bin"
    generate_kek_file(kek_path)
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    monkeypatch.setenv("CREDENTIAL_KMS_KEY_ID", "alias/og")
    get_settings.cache_clear()
    with pytest.raises(CredentialConfigurationError):
        get_credential_service().key_wrapper()


class _FakeKmsClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes]] = []

    def encrypt(self, **kwargs: Any) -> dict[str, Any]:
        key_id = str(kwargs["KeyId"])
        plaintext = kwargs["Plaintext"]
        assert isinstance(plaintext, bytes)
        self.calls.append(("encrypt", plaintext))
        return {"CiphertextBlob": b"KMSKEY|" + key_id.encode() + b"|" + plaintext}

    def decrypt(self, **kwargs: Any) -> dict[str, Any]:
        blob = kwargs["CiphertextBlob"]
        assert isinstance(blob, bytes)
        self.calls.append(("decrypt", blob))
        parts = blob.split(b"|", 2)
        if len(parts) != 3:
            raise ValueError("bad ciphertext")
        return {"Plaintext": parts[2]}


def test_aws_kms_wrapper_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    store_path = Path.cwd() / "creds.json"
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(store_path))
    get_settings.cache_clear()
    client = _FakeKmsClient()
    wrapper = AwsKmsWrapper("arn:aws:kms:test", client=client)
    service = CredentialService(get_settings(), wrapper=wrapper)
    summary = service.save_credential(
        name="ANTHROPIC_API_KEY", provider="anthropic", kind="key", value="sk-ant-secret"
    )
    assert summary.source == "store"
    assert "sk-ant-secret" not in store_path.read_text()
    payload = json.loads(store_path.read_text())
    envelope = payload["credentials"]["ANTHROPIC_API_KEY"]["envelope"]
    assert envelope["wrapped_key"]["wrap"] == "aws-kms"
    assert envelope["key_id"] == "kms:arn:aws:kms:test"

    restarted = CredentialService(
        get_settings(), wrapper=AwsKmsWrapper("arn:aws:kms:test", client=client)
    )
    assert restarted.resolve_credential("ANTHROPIC_API_KEY").value == "sk-ant-secret"  # type: ignore[union-attr]
    assert [call[0] for call in client.calls].count("encrypt") == 1
    assert [call[0] for call in client.calls].count("decrypt") == 1


def test_management_http_endpoints_never_return_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_store(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-secret")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()
    with TestClient(app) as client:
        initial = client.get("/admin/v1/provider-credentials", headers=ROOT)
        assert initial.status_code == 200
        body = initial.json()
        by_name = {item["name"]: item for item in body["credentials"]}
        assert by_name["OPENAI_API_KEY"]["source"] == "environment"
        assert by_name["ANTHROPIC_API_KEY"]["source"] == "unset"
        assert "env-secret" not in initial.text

        saved = client.put(
            "/admin/v1/provider-credentials/OPENAI_API_KEY",
            json={
                "provider": "openai",
                "value": "stored-secret",
                "companion": {"OPENAI_PROJECT_ID": "p1"},
            },
            headers=ROOT,
        )
        assert saved.status_code == 200
        assert saved.json()["credential"]["source"] == "store"
        assert "stored-secret" not in saved.text
        assert "p1" not in saved.text

        created = client.post(
            "/admin/v1/provider-credentials",
            json={
                "name": "OPENAI_API_KEY_SLOT_1",
                "provider": "openai",
                "kind": "slot",
                "value": "slot-secret",
            },
            headers=ROOT,
        )
        assert created.status_code == 201
        assert "slot-secret" not in created.text

        fetched = client.get("/admin/v1/provider-credentials/OPENAI_API_KEY", headers=ROOT)
        assert fetched.status_code == 200
        assert fetched.json()["credential"]["source"] == "store"
        assert "stored-secret" not in fetched.text

        deleted = client.delete("/admin/v1/provider-credentials/OPENAI_API_KEY", headers=ROOT)
        assert deleted.status_code == 200
        assert deleted.json() == {
            "name": "OPENAI_API_KEY",
            "deleted": True,
            "source": "environment",
        }

        missing = client.get("/admin/v1/provider-credentials/NOPE", headers=ROOT)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"

        invalid = client.put(
            "/admin/v1/provider-credentials/OPENAI_API_KEY",
            json={"provider": "openai", "value": ""},
            headers=ROOT,
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_request"

        unauthorized = client.get("/admin/v1/provider-credentials")
        assert unauthorized.status_code == 401


def test_management_endpoints_reject_inference_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_store(monkeypatch)

    class _FakeStore:
        def lookup(self, key_hash: str) -> Any:
            from opengateway.mojo_bridge.db import VirtualKeyRecord

            if key_hash != _hash_key("sk-og-tenant"):
                return None
            return VirtualKeyRecord(
                key_id="vk_test",
                name="tenant",
                is_admin=False,
                models=None,
                max_budget=None,
                budget_used=0.0,
            )

        def record_usage(self, key_id: str, total_tokens: int) -> None:
            pass

    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: _FakeStore())
    with TestClient(app) as client:
        response = client.get(
            "/admin/v1/provider-credentials",
            headers={"Authorization": "Bearer sk-og-tenant"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"


def test_dispatch_uses_stored_key_and_companion_base_url_over_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_store(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://env.example/v1")
    get_settings.cache_clear()
    service = get_credential_service()
    service.save_credential(name="OPENAI_API_KEY", provider="openai", kind="key", value="store-key")
    service.save_credential(
        name="OPENAI_BASE_URL",
        provider="openai",
        kind="companion",
        value="http://stored.example/v1",
    )
    seen: list[tuple[str, str | None]] = []

    class FakeProvider:
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            seen.append((api_key, base_url))

        async def chat(self, request: Any) -> ChatResponse:
            return ChatResponse(
                id="chatcmpl-fake",
                model=request.model,
                content="ok",
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        "opengateway.mojo_bridge.chat._load_provider_class", lambda _module: FakeProvider
    )
    envelope, _used = __import__("asyncio").run(
        chat_with_fallback(
            {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
        )
    )
    assert envelope["choices"][0]["message"]["content"] == "ok"
    assert seen == [("store-key", "http://stored.example/v1")]

    service.delete_credential("OPENAI_API_KEY")
    seen.clear()
    __import__("asyncio").run(
        chat_with_fallback(
            {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            primary_module="opengateway.providers.openai",
            fallback_module=None,
        )
    )
    assert seen[0][0] == "env-key"
