"""og CLI contract tests: parsing, envelopes, pagination, masking and login."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.cli.client import validate_base_url
from opengateway.cli.main import main
from opengateway.cli.masking import mask_data
from opengateway.main import app
from tests.cli_transport import StubTransport, TestClientTransport

ROOT_KEY = "sk-root-change-me"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "og-config"
    monkeypatch.setenv("OG_CONFIG_DIR", str(directory))
    monkeypatch.delenv("OG_TOKEN", raising=False)
    monkeypatch.delenv("OG_URL", raising=False)
    monkeypatch.delenv("OG_PROFILE", raising=False)
    return directory


def _run(
    argv: list[str],
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Any = None,
) -> tuple[int, dict[str, Any], str, str]:
    import io
    import tempfile

    with tempfile.TemporaryFile() as out:
        err = io.StringIO()
        kwargs: dict[str, Any] = {"out": out, "err": err, "transport": transport}
        if sleep is not None:
            kwargs["sleep"] = sleep
        code = main(argv, **kwargs)
        out.seek(0)
        raw = out.read().decode("utf-8")
    payload = json.loads(raw) if raw.strip() else {}
    return code, payload, raw, err.getvalue()


def test_schema_and_guide_envelopes(config_dir: Path) -> None:
    code, schema, _, _ = _run(["schema"])
    assert code == 0
    assert schema["schemaVersion"] == 1
    assert schema["command"] == "schema"
    assert schema["ok"] is True
    assert schema["error"] is None
    names = {entry["name"] for entry in schema["data"]["commands"]}
    assert {
        "keys.list",
        "keys.create",
        "budgets.list",
        "alerts.list",
        "workspaces.create",
        "users.list",
        "invites.create",
        "providers.credentials.list",
        "models.list",
        "pricing.list",
        "limits.get",
        "observability.status",
        "audit.events",
        "spend.report",
        "auth.login",
        "doctor",
        "api",
    } <= names
    assert schema["data"]["exitCodes"]["auth"]["code"] == 3
    assert schema["data"]["masking"]["failClosed"] is True
    command_paths = {
        (entry["http"]["method"], entry["http"]["path"])
        for entry in schema["data"]["commands"]
        if entry["http"]
    }
    assert ("GET", "/admin/v1/keys") in command_paths
    assert ("POST", "/admin/v1/device/codes") not in command_paths  # special login handles it
    assert ("POST", "/admin/v1/workspaces/{workspace_id}/keys") in command_paths

    code, filtered, _, _ = _run(["schema", "--command", "keys.list"])
    assert code == 0
    assert [entry["name"] for entry in filtered["data"]["commands"]] == ["keys.list"]

    code, guide, _, _ = _run(["guide"])
    assert code == 0
    assert guide["command"] == "guide"
    markdown = guide["data"]["markdown"]
    assert "og auth login" in markdown
    assert "never" in markdown.lower()
    assert "ROOT_KEY" in markdown
    assert any(
        choice["credential"].startswith("Master") for choice in guide["data"]["credentialChoices"]
    )


def test_https_policy_only_allows_loopback_plain_http() -> None:
    assert validate_base_url("https://gateway.example.com") == "https://gateway.example.com"
    assert validate_base_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert validate_base_url("http://localhost:8080") == "http://localhost:8080"
    assert validate_base_url("http://[::1]:8080") == "http://[::1]:8080"
    for bad in (
        "http://gateway.example.com",
        "http://10.0.0.2:8080",
        "ftp://localhost:8080",
        "http://user:pass@localhost:8080",
        "http://localhost:8080?token=x",
    ):
        code, payload, _, _ = _run(["--url", bad, "schema"])
        assert code == 2
        assert payload["error"]["code"] == "usage_error"
    # Valid https still works locally with a stub that never needs network for local commands.
    assert validate_base_url("https://localhost:8443/prefix/") == "https://localhost:8443/prefix"


def test_workspace_keys_pagination_and_review_ack(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OG_TOKEN", ROOT_KEY)
    transport = TestClientTransport(client)
    base = ["--url", "http://127.0.0.1:8080"]

    code, payload, _, _ = _run(
        [*base, "workspaces", "create", "--slug", "alpha", "--name", "Alpha"],
        transport=transport,
    )
    assert code == 0
    assert payload["command"] == "workspaces.create"
    workspace_id = payload["data"]["workspace"]["id"]

    code, masked, raw, _ = _run(
        [*base, "keys", "create", workspace_id, "--name", "svc"],
        transport=transport,
    )
    assert code == 0
    key = masked["data"]["key"]
    assert key["secret"] == "***"
    assert "sk-og-" not in raw

    code, revealed, _, _ = _run(
        [*base, "keys", "create", workspace_id, "--name", "svc2", "--show-secret"],
        transport=transport,
    )
    assert code == 0
    full_secret = revealed["data"]["key"]["secret"]
    assert full_secret.startswith("sk-og-")
    assert full_secret not in masked["data"]["key"].get("secret", "")

    code, page, _, _ = _run(
        [*base, "keys", "list", "--workspace-id", workspace_id, "--limit", "1"],
        transport=transport,
    )
    assert code == 0
    assert len(page["data"]["keys"]) == 1
    assert page["pagination"]["hasMore"] is True
    assert page["pagination"]["nextCursor"]
    code, page2, _, _ = _run(
        [
            *base,
            "keys",
            "list",
            "--workspace-id",
            workspace_id,
            "--limit",
            "1",
            "--cursor",
            page["pagination"]["nextCursor"],
        ],
        transport=transport,
    )
    assert code == 0
    assert page2["pagination"]["hasMore"] is False
    assert page2["pagination"]["nextCursor"] is None

    # Pausing with a live key is access-reducing -> 409 review_required, exit 6.
    code, conflict, _, _ = _run([*base, "workspaces", "pause", workspace_id], transport=transport)
    assert code == 6
    assert conflict["ok"] is False
    assert conflict["error"]["code"] == "review_required"
    assert conflict["error"]["status"] == 409
    digest = conflict["error"]["digest"]
    suspended_ids = {item["key_id"] for item in conflict["error"]["review"]["keys_suspended"]}
    assert key["id"] in suspended_ids
    assert digest

    code, applied, _, _ = _run(
        [*base, "workspaces", "pause", workspace_id, "--ack", digest],
        transport=transport,
    )
    assert code == 0
    assert applied["data"]["workspace"]["status"] == "paused"


def test_exit_codes_and_error_envelope(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = ["--url", "http://127.0.0.1:8080"]
    # Missing token -> auth exit 3.
    code, payload, _, _ = _run([*base, "keys", "list"])
    assert code == 3
    assert payload["error"]["code"] == "auth_required"

    class Responder:
        def __init__(self) -> None:
            self.response: Any = (500, {}, {"error": {"code": "internal_error", "message": "boom"}})

        def __call__(self, request: httpx.Request) -> Any:
            return self.response

    responder = Responder()
    transport = StubTransport(responder)
    monkeypatch.setenv("OG_TOKEN", ROOT_KEY)
    expectations = [
        ((401, {}, {"error": {"code": "invalid_api_key", "message": "no"}}), 3, "invalid_api_key"),
        (
            (403, {}, {"error": {"code": "session_required", "message": "no"}}),
            4,
            "session_required",
        ),
        ((404, {}, {"error": {"code": "not_found", "message": "no"}}), 5, "not_found"),
        ((400, {}, {"error": {"code": "invalid_request", "message": "no"}}), 7, "invalid_request"),
        ((422, {}, {"error": {"code": "unsupported", "message": "no"}}), 7, "unsupported"),
        ((500, {}, {"error": {"code": "internal_error", "message": "no"}}), 8, "internal_error"),
    ]
    for response, expected_code, expected_error in expectations:
        responder.response = response
        code, payload, _, _ = _run([*base, "keys", "list"], transport=transport)
        assert code == expected_code
        assert payload["ok"] is False
        assert payload["data"] is None
        assert payload["error"]["code"] == expected_error

    responder.response = httpx.ConnectError("connection refused")
    code, payload, _, _ = _run([*base, "keys", "list"], transport=transport)
    assert code == 9
    assert payload["error"]["code"] == "network_error"
    assert payload["error"]["retryable"] is True


def test_api_fail_closed_secret_masking(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OG_TOKEN", ROOT_KEY)
    body = {
        "secret": "plain-secret-value",
        "api_key": "some-arbitrary-value",
        "password": "hunter2-password",
        "nested": {
            "token": "abc123456789",
            "webhook_url": "https://hooks.example.com/secret",
            "unknown": "sk-proj-abcdef1234567890",
            "bearer": "Bearer abcdefghijklmnop",
            "session": "sess_abcdefghijklmnop",
            "dsn": "postgresql://user:verysecret@db:5432/app",
            "url": "https://example.com/hook?token=querysecret123",
        },
        "list": [{"apiKey": "AIzaSyABCDEFGHIJKLMNOPQRSTUV"}],
        "safe": "openai/gpt-4o-mini",
        "pagination": {"next_cursor": "opaque-cursor"},
    }
    transport = StubTransport(lambda request: (200, {}, {"next_cursor": "opaque-cursor", **body}))

    code, payload, raw, _ = _run(
        ["--url", "http://127.0.0.1:8080", "api", "GET", "/admin/v1/whatever"],
        transport=transport,
    )
    assert code == 0
    assert payload["command"] == "api"
    assert payload["ok"] is True
    assert payload["pagination"] == {"nextCursor": "opaque-cursor", "hasMore": True}
    for secret in (
        "plain-secret-value",
        "some-arbitrary-value",
        "hunter2-password",
        "abc123456789",
        "sk-proj-abcdef1234567890",
        "Bearer abcdefghijklmnop",
        "sess_abcdefghijklmnop",
        "verysecret",
        "querysecret123",
        "AIzaSyABCDEFGHIJKLMNOPQRSTUV",
    ):
        assert secret not in raw
    assert payload["data"]["safe"] == "openai/gpt-4o-mini"
    assert payload["data"]["secret"] == "***"
    assert payload["data"]["nested"]["unknown"] == "***"

    # Direct masking catches unknown objects fail-closed.
    assert mask_data(object()).startswith("***") or "object" not in str(mask_data(object())).lower()


def test_device_login_stores_user_only_profile_without_reading_master_key(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"approved": False}

    def hook(request: httpx.Request) -> None:
        if request.url.path == "/admin/v1/device/token" and not state["approved"]:
            # User approves in browser using their own root key; the CLI never sees it.
            from opengateway.control_plane.service import ControlPlaneService

            service = ControlPlaneService()
            data = service._load()
            record = next(
                item for item in data["device_codes"].values() if item["status"] == "pending"
            )
            response = client.post(
                "/admin/v1/device/approve",
                headers=ROOT,
                json={"user_code": record["user_code"]},
            )
            assert response.status_code == 200, response.text
            state["approved"] = True

    transport = TestClientTransport(client, hook=hook)
    code, payload, raw, err = _run(
        ["--url", "http://127.0.0.1:8080", "auth", "login", "--preset", "operator"],
        transport=transport,
        sleep=lambda _: None,
    )
    assert code == 0, raw
    assert payload["command"] == "auth.login"
    assert payload["data"]["status"] == "approved"
    assert payload["data"]["tokenStored"] is True
    assert "Open http://testserver/admin/v1/device/verify" in err
    assert "approve code" in err
    # CLI requests never carried the master key.
    for request in transport.requests:
        assert request.headers.get("authorization") != f"Bearer {ROOT_KEY}"
    credentials = config_dir / "credentials.json"
    assert credentials.exists()
    assert credentials.stat().st_mode & 0o777 == 0o600
    assert config_dir.stat().st_mode & 0o777 == 0o700
    stored = json.loads(credentials.read_text())
    token = stored["profiles"]["default"]["token"]
    assert token.startswith("sk-admin-og-")
    assert token != ROOT_KEY
    assert token not in raw
    assert stored["profiles"]["default"]["preset"] == "operator"

    # Profile token works for control-plane commands.
    code, status, raw_status, _ = _run(
        ["--url", "http://127.0.0.1:8080", "auth", "status"],
        transport=transport,
    )
    assert code == 0
    assert status["data"]["hasToken"] is True
    assert status["data"]["tokenSource"] == "profile"
    assert token not in raw_status

    code, ws, _, _ = _run(
        [
            "--url",
            "http://127.0.0.1:8080",
            "workspaces",
            "create",
            "--slug",
            "team-one",
            "--name",
            "Team",
        ],
        transport=transport,
    )
    assert code == 0
    assert ws["data"]["workspace"]["slug"] == "team-one"

    # Logout removes the profile token.
    code, logged_out, _, _ = _run(["auth", "logout"])
    assert code == 0
    assert logged_out["data"]["removed"] is True
    assert not credentials.exists()


def test_doctor_and_env_token_one_off(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = TestClientTransport(client)
    monkeypatch.setenv("OG_TOKEN", ROOT_KEY)
    code, payload, _, _ = _run(
        ["--url", "http://127.0.0.1:8080", "doctor"],
        transport=transport,
    )
    assert code == 0
    assert payload["data"]["ok"] is True
    checks = {check["name"]: check for check in payload["data"]["checks"]}
    assert checks["baseUrl"]["ok"] is True
    assert checks["health"]["ok"] is True
    assert checks["auth"]["ok"] is True
    assert checks["token"]["detail"].startswith("present (env:OG_TOKEN)")
    assert "sk-root" not in json.dumps(payload)

    code, payload, _, _ = _run(
        ["--url", "http://127.0.0.1:8080", "doctor"],
        transport=transport,
    )
    assert code == 0  # still env token; no profile written
    assert not (config_dir / "credentials.json").exists()
