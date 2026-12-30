"""Workload identity principal validation, exchange and precedence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from opengateway.config import Settings, get_settings
from opengateway.credentials.crypto import generate_kek_file
from opengateway.credentials.service import get_credential_service
from opengateway.credentials.workload import (
    WorkloadCredential,
    WorkloadIdentityExchangeError,
    exchange_workload_identity,
    reset_workload_cache,
)
from opengateway.errors import WorkloadIdentityError
from opengateway.main import app
from opengateway.mojo_bridge.routing import _provider_call_kwargs

ROOT = {"Authorization": "Bearer sk-root-good"}


def _write_token_file(name: str = "token.jwt") -> Path:
    path = Path.cwd() / name
    path.write_text("signed-workload-jwt", encoding="utf-8")
    return path


def test_workload_identity_principal_config_validation(tmp_path: Path) -> None:
    token_file = tmp_path / "token.jwt"
    token_file.write_text("jwt", encoding="utf-8")
    valid = {
        "workload_identities": [
            {
                "id": "ci-openai",
                "provider": "openai",
                "token_file": str(token_file),
                "audience": "https://gateway.example",
                "exchange_url": "https://exchange.test/token",
            }
        ]
    }
    settings = Settings(WORKLOAD_IDENTITIES_JSON=json.dumps(valid))
    assert settings.workload_identities[0].provider == "openai"
    assert settings.workload_identities[0].id == "ci-openai"

    bedrock = Settings(
        WORKLOAD_IDENTITIES_JSON=json.dumps(
            [
                {
                    "provider": "bedrock",
                    "token_file": str(token_file),
                    "role_arn": "arn:aws:iam::123:role/og",
                    "region": "us-west-2",
                }
            ]
        )
    )
    assert bedrock.workload_identities[0].id == "bedrock"

    with pytest.raises(ValidationError):
        Settings(
            WORKLOAD_IDENTITIES_JSON=json.dumps(
                [{"provider": "bedrock", "token_file": str(token_file)}]
            )
        )
    with pytest.raises(ValidationError):
        Settings(
            WORKLOAD_IDENTITIES_JSON=json.dumps(
                [{"provider": "bogus", "token_file": str(token_file)}]
            )
        )
    with pytest.raises(ValidationError):
        Settings(
            WORKLOAD_IDENTITIES_JSON=json.dumps(
                [
                    {
                        "id": "one",
                        "provider": "openai",
                        "token_file": str(token_file),
                        "audience": "a",
                    },
                    {
                        "id": "two",
                        "provider": "openai",
                        "token_file": str(token_file),
                        "audience": "a",
                    },
                ]
            )
        )
    with pytest.raises(ValidationError):
        Settings(
            WORKLOAD_IDENTITIES_JSON=json.dumps(
                [{"provider": "vertex", "token_file": str(token_file)}]
            )
        )
    with pytest.raises(ValidationError):
        Settings(
            WORKLOAD_IDENTITIES_JSON=json.dumps(
                [{"provider": "openai", "token_file": str(token_file)}]
            )
        )


def test_openai_oauth_token_exchange_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = _write_token_file()
    principal = Settings(
        WORKLOAD_IDENTITIES_JSON=json.dumps(
            [
                {
                    "provider": "openai",
                    "token_file": str(token_file),
                    "audience": "https://gateway.example",
                    "exchange_url": "https://exchange.test/token",
                }
            ]
        )
    ).workload_identities[0]
    calls: list[dict[str, Any]] = []

    def fake_post(url: str, data: dict[str, str], headers: dict[str, str], timeout: float) -> Any:
        calls.append({"url": url, "data": data, "headers": headers, "timeout": timeout})
        return httpx.Response(200, json={"access_token": "short-lived-token", "expires_in": 3600})

    monkeypatch.setattr("opengateway.credentials.workload.httpx.post", fake_post)
    first = exchange_workload_identity(principal)
    second = exchange_workload_identity(principal)
    assert isinstance(first, WorkloadCredential)
    assert first.access_token == "short-lived-token"
    assert first.as_provider_key() == "short-lived-token"
    assert second.access_token == "short-lived-token"
    assert len(calls) == 1
    assert calls[0]["url"] == "https://exchange.test/token"
    assert calls[0]["data"]["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert calls[0]["data"]["subject_token"] == "signed-workload-jwt"
    assert calls[0]["data"]["audience"] == "https://gateway.example"

    reset_workload_cache()
    exchange_workload_identity(principal)
    assert len(calls) == 2


def test_bedrock_assume_role_with_web_identity_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file = _write_token_file("bedrock.jwt")
    principal = Settings(
        WORKLOAD_IDENTITIES_JSON=json.dumps(
            [
                {
                    "provider": "bedrock",
                    "token_file": str(token_file),
                    "role_arn": "arn:aws:iam::123:role/og",
                    "region": "us-west-2",
                }
            ]
        )
    ).workload_identities[0]
    xml = """
<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <AssumeRoleWithWebIdentityResult>
    <Credentials>
      <AccessKeyId>ASIAEXAMPLE</AccessKeyId>
      <SecretAccessKey>secret-example</SecretAccessKey>
      <SessionToken>session-example</SessionToken>
      <Expiration>2030-01-01T00:00:00Z</Expiration>
    </Credentials>
  </AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>
"""

    def fake_post(url: str, data: dict[str, str], headers: dict[str, str], timeout: float) -> Any:
        assert url == "https://sts.us-west-2.amazonaws.com/"
        assert data["Action"] == "AssumeRoleWithWebIdentity"
        assert data["RoleArn"] == "arn:aws:iam::123:role/og"
        assert data["WebIdentityToken"] == "signed-workload-jwt"
        return httpx.Response(200, text=xml)

    monkeypatch.setattr("opengateway.credentials.workload.httpx.post", fake_post)
    credential = exchange_workload_identity(principal)
    assert credential.provider == "bedrock"
    assert credential.access_key_id == "ASIAEXAMPLE"
    assert credential.secret_access_key == "secret-example"
    assert credential.session_token == "session-example"
    assert credential.as_provider_key() == "ASIAEXAMPLE:secret-example:session-example"

    def failing_post(
        url: str, data: dict[str, str], headers: dict[str, str], timeout: float
    ) -> Any:
        return httpx.Response(
            200,
            text="<Response><Error><Message>not authorized</Message></Error></Response>",
        )

    reset_workload_cache()
    monkeypatch.setattr("opengateway.credentials.workload.httpx.post", failing_post)
    with pytest.raises(WorkloadIdentityExchangeError, match="not authorized"):
        exchange_workload_identity(principal)


def test_missing_token_file_exchange_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = Settings(
        WORKLOAD_IDENTITIES_JSON=json.dumps(
            [
                {
                    "provider": "openai",
                    "token_file": str(Path.cwd() / "missing.jwt"),
                    "audience": "https://gateway.example",
                }
            ]
        )
    ).workload_identities[0]
    with pytest.raises(WorkloadIdentityExchangeError):
        exchange_workload_identity(principal)


def test_workload_identity_takes_precedence_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kek = Path.cwd() / "kek.bin"
    generate_kek_file(kek)
    token_file = _write_token_file()
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "creds.json"))
    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
    monkeypatch.setenv(
        "WORKLOAD_IDENTITIES_JSON",
        json.dumps(
            [
                {
                    "provider": "openai",
                    "token_file": str(token_file),
                    "audience": "https://gateway.example",
                    "exchange_url": "https://exchange.test/token",
                }
            ]
        ),
    )
    get_settings.cache_clear()
    service = get_credential_service()
    service.save_credential(
        name="OPENAI_API_KEY", provider="openai", kind="key", value="stored-key"
    )

    # A failed exchange must surface an error, never stored/environment key.
    monkeypatch.setattr(
        "opengateway.credentials.workload.httpx.post",
        lambda *args, **kwargs: httpx.Response(503, json={"error": "unavailable"}),
    )
    with pytest.raises(WorkloadIdentityError):
        service.resolve_provider_credential("opengateway.providers.openai")
    with pytest.raises(WorkloadIdentityError):
        _provider_call_kwargs("opengateway.providers.openai", {})

    # A successful exchange wins over both stored and environment keys.
    monkeypatch.setattr(
        "opengateway.credentials.workload.httpx.post",
        lambda *args, **kwargs: httpx.Response(
            200, json={"access_token": "workload-token", "expires_in": 3600}
        ),
    )
    dispatched = service.resolve_provider_credential("opengateway.providers.openai")
    assert dispatched is not None
    assert dispatched.api_key == "workload-token"
    assert dispatched.source == "workload_identity"
    api_key, _base_url = _provider_call_kwargs("opengateway.providers.openai", {})
    assert api_key == "workload-token"

    with TestClient(app) as client:
        response = client.get("/admin/v1/workload-identities", headers=ROOT)
        assert response.status_code == 200
        principals = response.json()["principals"]
        assert principals[0]["provider"] == "openai"
        assert "signed-workload-jwt" not in response.text


def test_workload_identity_precedence_for_every_provider_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kek = Path.cwd() / "kek.bin"
    generate_kek_file(kek)
    token_file = _write_token_file("multi.jwt")
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "creds.json"))
    monkeypatch.setenv(
        "WORKLOAD_IDENTITIES_JSON",
        json.dumps(
            [
                {
                    "id": "wi-openai",
                    "provider": "openai",
                    "token_file": str(token_file),
                    "audience": "https://gateway.example",
                    "exchange_url": "https://exchange.test/openai",
                },
                {
                    "id": "wi-anthropic",
                    "provider": "anthropic",
                    "token_file": str(token_file),
                    "audience": "https://gateway.example",
                    "exchange_url": "https://exchange.test/anthropic",
                },
                {
                    "id": "wi-bedrock",
                    "provider": "bedrock",
                    "token_file": str(token_file),
                    "role_arn": "arn:aws:iam::123:role/og",
                    "region": "us-east-1",
                    "exchange_url": "https://exchange.test/bedrock",
                },
                {
                    "id": "wi-vertex",
                    "provider": "vertex",
                    "token_file": str(token_file),
                    "project": "my-project",
                    "exchange_url": "https://exchange.test/vertex",
                },
            ]
        ),
    )
    get_settings.cache_clear()
    service = get_credential_service()
    saved = {
        "openai": ("OPENAI_API_KEY", "stored-openai", "key"),
        "anthropic": ("ANTHROPIC_API_KEY", "stored-anthropic", "key"),
        "bedrock": ("AWS_BEARER_TOKEN_BEDROCK", "stored-bedrock", "bearer-token"),
        "vertex": ("VERTEX_ACCESS_TOKEN", "stored-vertex", "bearer-token"),
    }
    for provider, (name, value, kind) in saved.items():
        service.save_credential(name=name, provider=provider, kind=kind, value=value)
        monkeypatch.setenv(name, f"env-{provider}")

    modules = {
        "openai": "opengateway.providers.openai",
        "anthropic": "opengateway.providers.anthropic",
        "bedrock": "opengateway.providers.bedrock",
        "vertex": "opengateway.providers.vertex",
    }

    # Missing/failing token exchange must fail, never fall back to stored/env keys.
    monkeypatch.setattr(
        "opengateway.credentials.workload.httpx.post",
        lambda *args, **kwargs: httpx.Response(503, json={"error": "unavailable"}),
    )
    for _provider, module in modules.items():
        reset_workload_cache()
        with pytest.raises(WorkloadIdentityError):
            service.resolve_provider_credential(module)
        with pytest.raises(WorkloadIdentityError):
            service.preflight_provider_credential(module)

    bedrock_xml = """
<AssumeRoleWithWebIdentityResponse>
  <AssumeRoleWithWebIdentityResult>
    <Credentials>
      <AccessKeyId>ASIAWORKLOAD</AccessKeyId>
      <SecretAccessKey>secret-workload</SecretAccessKey>
      <SessionToken>session-workload</SessionToken>
      <Expiration>2030-01-01T00:00:00Z</Expiration>
    </Credentials>
  </AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>
"""

    def success_post(
        url: str, data: dict[str, str], headers: dict[str, str], timeout: float
    ) -> Any:
        if "bedrock" in url:
            return httpx.Response(200, text=bedrock_xml)
        return httpx.Response(
            200,
            json={"access_token": f"workload-{url.rsplit('/', 1)[-1]}", "expires_in": 3600},
        )

    monkeypatch.setattr("opengateway.credentials.workload.httpx.post", success_post)
    for provider, module in modules.items():
        reset_workload_cache()
        dispatched = service.resolve_provider_credential(module)
        assert dispatched is not None
        assert dispatched.source == "workload_identity"
        if provider == "bedrock":
            assert dispatched.api_key == "ASIAWORKLOAD:secret-workload:session-workload"
        else:
            assert dispatched.api_key == f"workload-{provider}"
        assert service.preflight_provider_credential(module) == dispatched.api_key
        assert dispatched.api_key not in {"stored-" + provider, "env-" + provider}
