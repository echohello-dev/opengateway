"""Regression tests for the core red-team security findings (C1, H3, H4, M5-M7)."""

from __future__ import annotations

import json
import shutil
import smtplib
import socket
import sqlite3
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from opengateway import alerts as alerts_mod
from opengateway.alerts import (
    _send_email,
    attempt_delivery,
    create_channel,
    evaluate_alerts,
    reset_delivery_state,
)
from opengateway.alerts import test_send as send_test_alert
from opengateway.budgets import (
    SpendRecord,
    create_budget,
    get_store,
    reset_store_cache,
)
from opengateway.config import (
    InsecureConfigurationError,
    Settings,
    get_settings,
    validate_startup_security,
)
from opengateway.credentials.crypto import (
    AwsKmsWrapper,
    CredentialConfigurationError,
    CredentialDecryptionError,
    FileKekWrapper,
    decrypt_credential,
    encrypt_credential,
    generate_kek_file,
)
from opengateway.credentials.store import (
    EncryptedFileCredentialStore,
    StoredCredentialRecord,
)
from opengateway.errors import GatewayError, InvalidRequestError
from opengateway.main import app

STRONG_ROOT = "sk-root-test-secure-key-1234"
ROOT = {"Authorization": f"Bearer {STRONG_ROOT}"}
REPO_ROOT = Path(__file__).resolve().parents[1]


# ── C1: default root key startup guard ──────────────────────────────────────


def test_startup_guard_rejects_default_empty_and_weak_root_keys() -> None:
    for weak in ("", "   ", "sk-root-change-me", "short", "aaaaaaaaaaaa"):
        with pytest.raises(InsecureConfigurationError):
            validate_startup_security(Settings(root_key=weak))
    validate_startup_security(Settings(root_key=STRONG_ROOT))
    validate_startup_security(
        Settings(root_key="sk-root-change-me", allow_insecure_dev_defaults=True)
    )


def test_fastapi_lifespan_refuses_default_root_key_without_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings.cache_clear()
    with pytest.raises(InsecureConfigurationError), TestClient(app):
        pass
    monkeypatch.setenv("OG_ALLOW_INSECURE_DEV_DEFAULTS", "1")
    get_settings.cache_clear()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_mojo_bridge_startup_guard_raises_for_default_root_key() -> None:
    from opengateway.mojo_bridge import validate_startup_config

    get_settings.cache_clear()
    with pytest.raises(InsecureConfigurationError):
        validate_startup_config()


def test_compose_and_env_example_do_not_ship_default_root_key() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    env_example = (REPO_ROOT / ".env.example").read_text()
    assert "sk-root-change-me" not in compose
    assert "ROOT_KEY:?" in compose
    assert "ROOT_KEY=sk-root-change-me" not in env_example


# ── H3: alert webhook SSRF hardening ────────────────────────────────────────


def _webhook_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "alert_allow_private_webhooks": False,
        "alert_webhook_allowed_hosts": [],
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.8/hook",
        "https://[::1]/hook",
        "ftp://hooks.slack.com/services/x",
        "https://user:pass@hooks.slack.com/services/x",
        "https://evil.example/hook",
    ],
)
def test_webhook_validation_blocks_ssrf_targets(url: str) -> None:
    with pytest.raises(InvalidRequestError):
        alerts_mod.validate_webhook_destination(url, _webhook_settings())


def test_webhook_validation_resolves_once_and_blocks_private_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _webhook_settings(alert_webhook_allowed_hosts=["internal.example"])

    def _private_dns(host: str, port: int, type: int = 0) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ]

    monkeypatch.setattr(alerts_mod.socket, "getaddrinfo", _private_dns)
    with pytest.raises(InvalidRequestError):
        alerts_mod.validate_webhook_destination("https://internal.example/hook", settings)

    def _public_dns(host: str, port: int, type: int = 0) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(alerts_mod.socket, "getaddrinfo", _public_dns)
    target = alerts_mod.validate_webhook_destination(
        "https://hooks.slack.com/services/T/B/X", _webhook_settings()
    )
    assert target.pin is True
    assert target.resolved_ip == "93.184.216.34"
    assert target.pinned_url.startswith("https://93.184.216.34/")
    assert target.host_header == "hooks.slack.com"


def test_channel_and_test_send_reject_metadata_webhook() -> None:
    get_settings.cache_clear()
    with pytest.raises(InvalidRequestError):
        create_channel(
            name="metadata",
            kind="slack",
            config={"webhook_url": "http://169.254.169.254/latest/meta-data/"},
        )
    with pytest.raises(InvalidRequestError):
        send_test_alert(
            "actor",
            kind="slack",
            webhook_url="http://169.254.169.254/latest/meta-data/",
        )


def test_local_webhook_sink_requires_explicit_private_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _webhook_settings()
    with pytest.raises(InvalidRequestError):
        alerts_mod.validate_webhook_destination("http://127.0.0.1:9101/hook", settings)
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    get_settings.cache_clear()
    target = alerts_mod.validate_webhook_destination("http://127.0.0.1:9101/hook", get_settings())
    assert target.pin is True
    assert target.host == "127.0.0.1"


def test_workspace_scoped_principal_cannot_test_send_arbitrary_webhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", STRONG_ROOT)
    get_settings.cache_clear()
    with TestClient(app) as client:
        ws = client.post(
            "/admin/v1/workspaces", json={"slug": "ws-a", "name": "WS A"}, headers=ROOT
        )
        assert ws.status_code == 201, ws.text
        ws_id = ws.json()["workspace"]["id"]
        session = client.post("/admin/v1/sessions", json={}, headers=ROOT)
        assert session.status_code == 201, session.text
        session_headers = {"X-OG-Session": session.json()["session_token"]}
        admin_key = client.post(
            "/admin/v1/admin-keys",
            json={"name": "ws-admin", "preset": "workspace-admin", "workspace_id": ws_id},
            headers=session_headers,
        )
        assert admin_key.status_code == 201, admin_key.text
        secret = admin_key.json()["admin_key"]["secret"]
        denied = client.post(
            "/admin/v1/alerts/test-send",
            headers={"Authorization": f"Bearer {secret}"},
            json={"kind": "slack", "webhook_url": "https://hooks.slack.com/services/T/B/X"},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "permission_denied"


# ── M5: SMTP STARTTLS downgrade refusal ─────────────────────────────────────


def test_smtp_starttls_failure_refuses_plaintext_login_and_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _NoStartTlsSmtp:
        def __init__(self, host: str, port: int, timeout: int = 10) -> None:
            calls.append("connect")

        def starttls(self) -> None:
            calls.append("starttls")
            raise smtplib.SMTPNotSupportedError("STARTTLS not supported")

        def login(self, username: str, password: str) -> None:
            calls.append("login")

        def sendmail(self, sender: str, recipients: list[str], message: str) -> None:
            calls.append("sendmail")

        def quit(self) -> None:
            calls.append("quit")

    monkeypatch.setattr(alerts_mod.smtplib, "SMTP", _NoStartTlsSmtp)
    settings = Settings(
        smtp_host="smtp.example.test",
        smtp_port=587,
        smtp_use_tls=True,
        smtp_username="user",
        smtp_password="secret",
        smtp_from="alerts@example.test",
    )
    with pytest.raises(GatewayError) as exc:
        _send_email(
            settings=settings,
            recipient="ops@example.test",
            subject="subject",
            body="body",
        )
    assert "STARTTLS" in exc.value.message
    assert "starttls" in calls
    assert "login" not in calls
    assert "sendmail" not in calls


# ── H4: KMS/envelope binding and KEK file safety ────────────────────────────


class _ContextKmsClient:
    def __init__(self) -> None:
        self.encrypt_calls: list[dict[str, Any]] = []
        self.decrypt_calls: list[dict[str, Any]] = []

    def encrypt(self, **kwargs: Any) -> dict[str, Any]:
        self.encrypt_calls.append(dict(kwargs))
        key_id = str(kwargs["KeyId"])
        context = kwargs.get("EncryptionContext")
        assert isinstance(context, dict)
        meta = json.dumps(context, sort_keys=True).encode("utf-8")
        return {
            "CiphertextBlob": b"KMS|"
            + key_id.encode("utf-8")
            + b"|"
            + meta
            + b"|"
            + kwargs["Plaintext"]
        }

    def decrypt(self, **kwargs: Any) -> dict[str, Any]:
        self.decrypt_calls.append(dict(kwargs))
        key_id = str(kwargs["KeyId"])
        context = kwargs.get("EncryptionContext")
        assert isinstance(context, dict)
        blob = bytes(kwargs["CiphertextBlob"])
        parts = blob.split(b"|", 3)
        if len(parts) != 4 or parts[1].decode() != key_id:
            raise ValueError("wrong KMS key")
        if parts[2].decode() != json.dumps(context, sort_keys=True):
            raise ValueError("wrong EncryptionContext")
        return {"Plaintext": parts[3]}


def test_kms_encrypt_decrypt_pass_key_id_and_credential_context() -> None:
    client = _ContextKmsClient()
    wrapper = AwsKmsWrapper("arn:aws:kms:test", client=client)
    envelope = encrypt_credential(wrapper, "super-secret", credential_name="OPENAI_API_KEY")
    assert envelope["credential_name"] == "OPENAI_API_KEY"
    assert client.encrypt_calls[0]["KeyId"] == "arn:aws:kms:test"
    assert client.encrypt_calls[0]["EncryptionContext"] == {
        "opengateway:credential_name": "OPENAI_API_KEY",
        "opengateway:key_id": "kms:arn:aws:kms:test",
    }
    assert decrypt_credential(wrapper, envelope, credential_name="OPENAI_API_KEY") == "super-secret"
    assert client.decrypt_calls[0]["KeyId"] == "arn:aws:kms:test"
    assert (
        client.decrypt_calls[0]["EncryptionContext"] == client.encrypt_calls[0]["EncryptionContext"]
    )


def test_envelope_cannot_be_swapped_or_tampered() -> None:
    key_path = Path("kek.bin")
    generate_kek_file(key_path)
    wrapper = FileKekWrapper(key_path)
    first = encrypt_credential(wrapper, "first", credential_name="OPENAI_API_KEY")
    second = encrypt_credential(wrapper, "second", credential_name="ANTHROPIC_API_KEY")
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, second, credential_name="OPENAI_API_KEY")
    swapped = dict(first)
    swapped["sealed"] = dict(first["sealed"])
    swapped["sealed"]["ciphertext"] = second["sealed"]["ciphertext"]
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(wrapper, swapped, credential_name="OPENAI_API_KEY")
    # Swapping a KMS envelope between credential names fails context checks.
    kms_client = _ContextKmsClient()
    kms_wrapper = AwsKmsWrapper("arn:aws:kms:test", client=kms_client)
    kms_envelope = encrypt_credential(kms_wrapper, "secret", credential_name="OPENAI_API_KEY")
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(kms_wrapper, kms_envelope, credential_name="ANTHROPIC_API_KEY")
    # A wrapper configured with a different KMS key id rejects the envelope.
    other_wrapper = AwsKmsWrapper("arn:aws:kms:other", client=kms_client)
    with pytest.raises(CredentialDecryptionError):
        decrypt_credential(other_wrapper, kms_envelope, credential_name="OPENAI_API_KEY")


def test_generate_kek_file_refuses_symlink_overwrite_and_enforces_permissions() -> None:
    key_path = Path("new-kek.bin")
    generate_kek_file(key_path)
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        generate_kek_file(key_path)

    victim = Path("victim.bin")
    link = Path("kek-link.bin")
    link.symlink_to(victim)
    with pytest.raises(OSError):
        generate_kek_file(link)
    assert not victim.exists()

    key_path.chmod(0o644)
    with pytest.raises(CredentialConfigurationError):
        FileKekWrapper(key_path)


def test_helm_kms_env_renders_into_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configmap_template = (REPO_ROOT / "helm/opengateway/templates/configmap.yaml").read_text()
    assert "CREDENTIAL_KMS_KEY_ID" in configmap_template
    assert "CREDENTIAL_KMS_REGION" in configmap_template
    assert "CREDENTIAL_KEK_KMS_KEY_ID" not in configmap_template
    assert "boto3" in (REPO_ROOT / "Dockerfile").read_text()

    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm binary not installed")
    rendered = subprocess.run(
        [
            helm,
            "template",
            "og",
            str(REPO_ROOT / "helm/opengateway"),
            "--set",
            "credentialKek.mode=kms",
            "--set",
            "credentialKek.kms.keyId=arn:aws:kms:test",
            "--set",
            "credentialKek.kms.region=us-east-1",
            "--set",
            "secrets.masterKey=helm-test-secret",
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    documents = [doc for doc in yaml.safe_load_all(rendered.stdout) if isinstance(doc, dict)]
    configmap = next(
        doc
        for doc in documents
        if doc.get("kind") == "ConfigMap"
        and doc.get("metadata", {}).get("name", "").endswith("-config")
    )
    data = configmap["data"]
    assert data["CREDENTIAL_KMS_KEY_ID"] == "arn:aws:kms:test"
    assert data["CREDENTIAL_KMS_REGION"] == "us-east-1"
    for key, value in data.items():
        monkeypatch.setenv(str(key), str(value))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(tmp_path / "creds.json"))
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.credential_kms_key_id == "arn:aws:kms:test"
    assert settings.credential_kms_region == "us-east-1"


# ── M6/M7: encrypted channel config, private SQLite, atomic stores/deliveries ─


def test_alert_channel_secrets_are_encrypted_at_rest_and_summary_allowlisted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROOT_KEY", STRONG_ROOT)
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    db_path = tmp_path / "gov" / "budgets.sqlite3"
    monkeypatch.setenv("BUDGET_STORE", "sqlite")
    monkeypatch.setenv("BUDGET_DB_PATH", str(db_path))
    get_settings.cache_clear()
    reset_store_cache()

    secret_url = "http://127.0.0.1:9101/hook?token=top-secret"
    channel = create_channel(
        name="slack",
        kind="slack",
        config={
            "webhook_url": secret_url,
            "password": "hunter2",
            "apiKey": "openaiish-secret",
            "authorization": "Bearer abc",
            "channel": "#ops",
        },
    )
    assert "webhook_url" not in channel["config"]
    assert "password" not in channel["config"]
    assert "apiKey" not in channel["config"]
    assert "authorization" not in channel["config"]
    assert channel["config"]["channel"] == "#ops"

    raw = (
        sqlite3.connect(db_path)
        .execute("SELECT config FROM governance_alert_channels WHERE id = ?", (channel["id"],))
        .fetchone()
    )
    assert raw is not None
    stored = str(raw[0])
    assert secret_url not in stored
    assert "hunter2" not in stored
    assert "openaiish-secret" not in stored
    assert "Bearer abc" not in stored
    assert "__og_encrypted_secrets__" in stored

    assert get_store().get_channel(channel["id"])["config"]["webhook_url"] == secret_url
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700


def test_credential_store_concurrent_updates_across_instances_are_not_lost(
    tmp_path: Path,
) -> None:
    path = tmp_path / "provider-credentials.json"
    stores = [EncryptedFileCredentialStore(path), EncryptedFileCredentialStore(path)]
    barrier = threading.Barrier(16)

    def _writer(index: int) -> None:
        barrier.wait(timeout=5)
        stores[index % 2].put_record(
            StoredCredentialRecord(
                name=f"KEY_{index:02d}",
                provider="openai",
                kind="key",
                envelope={"v": 1},
                created_at="2026-12-31T00:00:00Z",
                updated_at="2026-12-31T00:00:00Z",
            )
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_writer, range(16)))
    records = stores[0].list_records()
    assert {record.name for record in records} == {f"KEY_{index:02d}" for index in range(16)}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_alert_evaluation_is_deduplicated_under_concurrency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROOT_KEY", STRONG_ROOT)
    monkeypatch.setenv("BUDGET_STORE", "sqlite")
    monkeypatch.setenv("BUDGET_DB_PATH", str(tmp_path / "budgets.sqlite3"))
    get_settings.cache_clear()
    reset_store_cache()
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    create_budget(
        scope="key",
        target="vk_test",
        limit_usd=100.0,
        window="day",
        thresholds=[50],
        now=now,
    )
    get_store().insert_spend(
        SpendRecord(
            id="spend_1",
            occurred_at=now.isoformat().replace("+00:00", "Z"),
            accepted_at=now.isoformat().replace("+00:00", "Z"),
            key_id="vk_test",
            person_id="user-1",
            model="local-writer",
            workspace_id="ws-1",
            org_id="org-1",
            groups=(),
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost_usd=60.0,
            priced=True,
        )
    )
    barrier = threading.Barrier(4)

    def _evaluate(_index: int) -> int:
        barrier.wait(timeout=5)
        return len(evaluate_alerts(now=now))

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(_evaluate, range(4)))
    assert sum(counts) == 1
    assert len(get_store().list_alerts(budget_id=get_store().list_budgets()[0].id)) == 1


def test_delivery_attempt_is_claimed_once_across_concurrent_callers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROOT_KEY", STRONG_ROOT)
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    monkeypatch.setenv("BUDGET_STORE", "sqlite")
    monkeypatch.setenv("BUDGET_DB_PATH", str(tmp_path / "budgets.sqlite3"))
    get_settings.cache_clear()
    reset_store_cache()
    reset_delivery_state()
    channel = create_channel(
        name="stub",
        kind="slack",
        config={"webhook_url": "http://127.0.0.1:9101/hook"},
    )
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    timestamp = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
    get_store().save_delivery(
        {
            "id": "dlv_race",
            "alert_id": "alr_race",
            "channel_id": channel["id"],
            "channel_kind": "slack",
            "recipient": "slack-webhook",
            "recipient_role": "admin",
            "redacted": False,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 5,
            "last_error": None,
            "payload": {"subject": "s", "body": "b"},
            "created_at": timestamp,
            "updated_at": timestamp,
            "next_attempt_at": None,
            "sent_at": None,
        }
    )
    sent: list[str] = []
    lock = threading.Lock()

    def _fake_deliver(**kwargs: Any) -> None:
        time.sleep(0.15)
        with lock:
            sent.append(str(kwargs["recipient"]))

    monkeypatch.setattr(alerts_mod, "_deliver_payload", _fake_deliver)
    barrier = threading.Barrier(2)

    def _attempt(_index: int) -> dict[str, Any]:
        barrier.wait(timeout=5)
        return attempt_delivery("dlv_race", now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_attempt, range(2)))
    final = get_store().get_delivery("dlv_race")
    assert final is not None
    assert final["status"] == "sent"
    assert final["attempts"] == 1
    assert len(sent) == 1


def test_credential_service_rejects_swapped_record_envelopes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from opengateway.credentials.service import CredentialService

    monkeypatch.setenv("ROOT_KEY", STRONG_ROOT)
    store_path = tmp_path / "creds.json"
    kek_path = tmp_path / "kek.bin"
    generate_kek_file(kek_path)
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(store_path))
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek_path))
    get_settings.cache_clear()
    service = CredentialService(get_settings())
    service.save_credential(
        name="OPENAI_API_KEY", provider="openai", kind="key", value="sk-openai-secret"
    )
    service.save_credential(
        name="ANTHROPIC_API_KEY",
        provider="anthropic",
        kind="key",
        value="sk-anthropic-secret",
    )
    payload = json.loads(store_path.read_text())
    credentials = payload["credentials"]
    openai_env = credentials["OPENAI_API_KEY"]["envelope"]
    credentials["OPENAI_API_KEY"]["envelope"] = credentials["ANTHROPIC_API_KEY"]["envelope"]
    credentials["ANTHROPIC_API_KEY"]["envelope"] = openai_env
    store_path.write_text(json.dumps(payload))
    with pytest.raises(CredentialDecryptionError):
        service.resolve_credential("OPENAI_API_KEY")


def test_local_sqlite_stores_use_owner_only_permissions(tmp_path: Path) -> None:
    from opengateway.audit import SQLiteAuditStore
    from opengateway.response_store import SQLiteResponseStore
    from opengateway.traces import SQLiteTraceStore

    traces_path = tmp_path / "private" / "traces.sqlite3"
    audit_path = tmp_path / "private" / "audit.sqlite3"
    responses_path = tmp_path / "private" / "responses.sqlite3"
    SQLiteTraceStore(str(traces_path))
    SQLiteAuditStore(str(audit_path))
    SQLiteResponseStore(str(responses_path))
    for path in (traces_path, audit_path, responses_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(traces_path.parent.stat().st_mode) == 0o700
