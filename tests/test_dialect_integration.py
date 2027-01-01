"""Dialect routes integrate with control-plane policy, routers and failover (#128-#130)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from tests.dialect_utils import install_fake_provider

ROOT = {"Authorization": "Bearer sk-root-change-me"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _providers(names: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "id": name,
            "module": f"opengateway.providers.fake_{name}",
            "requires_key": False,
        }
        for name in names
    ]


def _workspace(client: TestClient, slug: str, policy: dict[str, Any] | None = None) -> Any:
    body: dict[str, Any] = {"slug": slug, "name": slug.title()}
    if policy is not None:
        body["policy"] = policy
    response = client.post("/admin/v1/workspaces", json=body, headers=ROOT)
    assert response.status_code == 201, response.text
    return response.json()["workspace"]


def _key(client: TestClient, workspace_id: str, models: list[str] | None = None) -> Any:
    body: dict[str, Any] = {"name": "dialect-key"}
    if models is not None:
        body["models"] = models
    response = client.post(f"/admin/v1/workspaces/{workspace_id}/keys", json=body, headers=ROOT)
    assert response.status_code == 201, response.text
    return response.json()["key"]


def test_dialect_routes_respect_workspace_provider_policy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_provider(monkeypatch, "opengateway.providers.fake_alpha", content="from-alpha")
    install_fake_provider(monkeypatch, "opengateway.providers.fake_beta", content="from-beta")
    monkeypatch.setenv("PROVIDERS_JSON", json.dumps(_providers(["alpha", "beta"])))
    monkeypatch.setenv(
        "MODELS_JSON",
        json.dumps(
            [
                {
                    "id": "team/dialect-model",
                    "aliases": ["dialect-model"],
                    "routes": {
                        "openai": {
                            "providers": [
                                {"provider": "alpha", "model": "m", "input_price_per_1k": 0},
                                {"provider": "beta", "model": "m", "input_price_per_1k": 1},
                            ]
                        }
                    },
                }
            ]
        ),
    )
    get_settings.cache_clear()
    workspace = _workspace(client, "dialect-policy", {"provider_allowlist": ["beta"]})
    key = _key(client, workspace["id"], ["team/dialect-model"])
    headers = {"x-api-key": key["secret"], "anthropic-version": "2023-06-01"}

    messages = client.post(
        "/v1/messages",
        json={
            "model": "team/dialect-model",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=headers,
    )
    assert messages.status_code == 200, messages.text
    assert messages.json()["content"][0]["text"] == "from-beta"

    responses = client.post(
        "/v1/responses",
        json={"model": "team/dialect-model", "input": "hi"},
        headers={"Authorization": f"Bearer {key['secret']}"},
    )
    assert responses.status_code == 200, responses.text
    assert responses.json()["output"][0]["content"][0]["text"] == "from-beta"

    # A provider-allow header cannot escape the workspace policy.
    denied = client.post(
        "/v1/messages",
        json={
            "model": "team/dialect-model",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={**headers, "x-og-provider": "alpha"},
    )
    assert denied.status_code == 422
    assert denied.json()["error"]["code"] == "provider_not_served"


def test_dialect_routes_respect_workspace_pause(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_provider(monkeypatch, "opengateway.providers.fake_pause", content="ok")
    monkeypatch.setenv("PROVIDERS_JSON", json.dumps(_providers(["pause"])))
    monkeypatch.setenv(
        "MODELS_JSON",
        json.dumps(
            [
                {
                    "id": "team/pause-model",
                    "routes": {"openai": {"providers": [{"provider": "pause", "model": "m"}]}},
                }
            ]
        ),
    )
    get_settings.cache_clear()
    workspace = _workspace(client, "dialect-pause")
    key = _key(client, workspace["id"], ["team/pause-model"])
    review = client.post(f"/admin/v1/workspaces/{workspace['id']}/pause", json={}, headers=ROOT)
    assert review.status_code == 409
    applied = client.post(
        f"/admin/v1/workspaces/{workspace['id']}/pause",
        json={"acknowledge": review.json()["digest"]},
        headers=ROOT,
    )
    assert applied.status_code == 200
    response = client.post(
        "/v1/responses",
        json={"model": "team/pause-model", "input": "hi"},
        headers={"Authorization": f"Bearer {key['secret']}"},
    )
    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "permission_denied"
    assert "paused" in body["error"]["message"].lower()


def test_router_model_ids_resolve_for_messages_and_responses(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_provider(monkeypatch, "opengateway.providers.fake_r1", content="one")
    install_fake_provider(monkeypatch, "opengateway.providers.fake_r2", content="two")
    monkeypatch.setenv("PROVIDERS_JSON", json.dumps(_providers(["r1", "r2"])))
    monkeypatch.setenv(
        "MODELS_JSON",
        json.dumps(
            [
                {
                    "id": "r/one",
                    "routes": {"openai": {"providers": [{"provider": "r1", "model": "one"}]}},
                },
                {
                    "id": "r/two",
                    "routes": {"openai": {"providers": [{"provider": "r2", "model": "two"}]}},
                },
            ]
        ),
    )
    monkeypatch.setenv(
        "ROUTERS_JSON",
        json.dumps(
            [
                {
                    "id": "router/dialect-order",
                    "strategy": "ordered",
                    "members": ["r/one", "r/two"],
                }
            ]
        ),
    )
    get_settings.cache_clear()
    messages = client.post(
        "/v1/messages",
        json={
            "model": "router/dialect-order",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"x-api-key": "sk-root-change-me", "anthropic-version": "2023-06-01"},
    )
    assert messages.status_code == 200, messages.text
    assert messages.json()["model"] == "router/dialect-order"
    assert messages.json()["content"][0]["text"] == "one"

    responses = client.post(
        "/v1/responses",
        json={"model": "router/dialect-order", "input": "hi"},
        headers=ROOT,
    )
    assert responses.status_code == 200, responses.text
    assert responses.json()["model"] == "router/dialect-order"
    assert responses.json()["output"][0]["content"][0]["text"] == "one"


def test_dialect_max_attempts_header_controls_fallback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Primary raises a retryable transport failure; fallback succeeds.
    from opengateway.providers.base import BaseProvider, ChatRequest, ChatResponse

    class FailPrimary(BaseProvider):
        async def chat(self, request: ChatRequest) -> ChatResponse:
            raise httpx.ConnectError("down")

        async def chat_stream(self, request: ChatRequest):
            if False:
                yield ""

    import sys
    import types

    module = types.ModuleType("opengateway.providers.fake_fail_primary")
    module.FailPrimary = FailPrimary  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "opengateway.providers.fake_fail_primary", module)
    install_fake_provider(monkeypatch, "opengateway.providers.fake_backup", content="backup")
    monkeypatch.setenv(
        "PROVIDERS_JSON",
        json.dumps(
            [
                {
                    "id": "failp",
                    "module": "opengateway.providers.fake_fail_primary",
                    "requires_key": False,
                },
                {
                    "id": "backup",
                    "module": "opengateway.providers.fake_backup",
                    "requires_key": False,
                },
            ]
        ),
    )
    monkeypatch.setenv(
        "MODELS_JSON",
        json.dumps(
            [
                {
                    "id": "team/failover",
                    "routes": {
                        "openai": {
                            "providers": [
                                {
                                    "provider": "failp",
                                    "model": "m",
                                    "input_price_per_1k": 0,
                                    "output_price_per_1k": 0,
                                },
                                {
                                    "provider": "backup",
                                    "model": "m",
                                    "input_price_per_1k": 1,
                                    "output_price_per_1k": 1,
                                },
                            ]
                        }
                    },
                }
            ]
        ),
    )
    get_settings.cache_clear()
    headers = {"x-api-key": "sk-root-change-me", "anthropic-version": "2023-06-01"}
    body = {
        "model": "team/failover",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "hi"}],
    }
    single = client.post("/v1/messages", json=body, headers={**headers, "x-og-max-attempts": "1"})
    assert single.status_code == 502
    assert single.json()["error"]["code"] == "upstream_error"
    fallback = client.post("/v1/messages", json=body, headers=headers)
    assert fallback.status_code == 200
    assert fallback.json()["content"][0]["text"] == "backup"
    # Invalid header is a client error in the dialect envelope.
    invalid = client.post("/v1/messages", json=body, headers={**headers, "x-og-max-attempts": "0"})
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_request"
