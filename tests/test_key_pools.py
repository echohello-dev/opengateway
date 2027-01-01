"""Provider key-pool configuration, selection, cooldowns and dispatch."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.credentials.crypto import generate_kek_file
from opengateway.credentials.pools import (
    KeyPoolConfigurationError,
    KeyPoolManager,
    load_key_pools,
    parse_key_pools_text,
)
from opengateway.credentials.service import get_credential_service
from opengateway.main import app
from opengateway.mojo_bridge.routing import chat_with_fallback
from opengateway.providers.base import ChatResponse

ROOT = {"Authorization": "Bearer sk-root-good"}


def _pool_yaml() -> str:
    return """
key_pools:
  - provider: openai
    strategy: fill-first
    cooldown_seconds: 30
    entries:
      - id: key-1
        credential: OPENAI_API_KEY_1
        availability: global
      - id: key-2
        credential: OPENAI_API_KEY_2
        availability:
          - ws-b
      - id: key-3
        credential: OPENAI_API_KEY_3
"""


def test_load_key_pools_from_yaml_file_and_json_inline(tmp_path: Path) -> None:
    yaml_file = tmp_path / "pools.yaml"
    yaml_file.write_text(_pool_yaml(), encoding="utf-8")
    pools = load_key_pools(file_path=str(yaml_file))
    assert len(pools) == 1
    pool = pools[0]
    assert pool.provider == "openai"
    assert pool.strategy == "fill-first"
    assert pool.cooldown_seconds == 30
    assert [entry.id for entry in pool.entries] == ["key-1", "key-2", "key-3"]
    assert pool.entries[0].availability == "global"
    assert pool.entries[1].availability == ["ws-b"]
    assert pool.entries[2].availability == "global"

    pools_json = load_key_pools(
        inline=[
            {
                "provider": "anthropic",
                "strategy": "rotate",
                "entries": [{"id": "a", "credential": "ANTHROPIC_API_KEY"}],
            }
        ]
    )
    assert pools_json[0].strategy == "rotate"
    assert pools_json[0].entries[0].availability == "global"


def test_settings_parse_inline_key_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PROVIDER_KEY_POOLS_JSON",
        json.dumps(
            [
                {
                    "provider": "openai",
                    "strategy": "rotate",
                    "entries": [
                        {"id": "one", "credential": "OPENAI_API_KEY_1"},
                        {
                            "id": "two",
                            "credential": "OPENAI_API_KEY_2",
                            "availability": ["ws-a"],
                        },
                    ],
                }
            ]
        ),
    )
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.provider_key_pools[0].strategy == "rotate"
    assert settings.provider_key_pools[0].entries[1].availability == ["ws-a"]


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "key_pools:\n  - provider: openai\n    strategy: nope\n    entries:\n      - id: a\n        credential: OPENAI_API_KEY",
        "key_pools:\n  - provider: openai\n    entries: []",
        "key_pools:\n  - provider: openai\n    entries:\n      - id: a\n        credential: OPENAI_API_KEY\n      - id: a\n        credential: OPENAI_API_KEY_2",
        "key_pools:\n  - provider: openai\n    entries:\n      - id: a\n        credential: OPENAI_API_KEY\n        availability: []",
        "key_pools:\n  - provider: openai\n    entries:\n      - id: a\n        credential: OPENAI_API_KEY\n  - provider: openai\n    entries:\n      - id: b\n        credential: OPENAI_API_KEY_2",
        "key_pools:\n  - provider: openai\n    entries:\n      - id: a\n        credential: lowercase",
    ],
)
def test_invalid_key_pool_configuration_rejected(bad_yaml: str) -> None:
    with pytest.raises(KeyPoolConfigurationError):
        parse_key_pools_text(bad_yaml)


def test_fill_first_selection_workspace_allow_list_and_skip_unavailable() -> None:
    pool = parse_key_pools_text(_pool_yaml())[0]
    manager = KeyPoolManager(clock=lambda: 100.0)
    available = {"OPENAI_API_KEY_1", "OPENAI_API_KEY_2", "OPENAI_API_KEY_3"}

    first = manager.select(
        pool,
        workspace_id=None,
        credential_available=lambda name: name in available,
    )
    assert first is not None and first.id == "key-1"

    # Workspace ws-b still prefers key-1 while healthy; ws-a cannot see key-2.
    for workspace in (None, "ws-a", "ws-b"):
        selected = manager.select(
            pool,
            workspace_id=workspace,
            credential_available=lambda name: name in available,
        )
        assert selected is not None and selected.id == "key-1"

    available = {"OPENAI_API_KEY_1", "OPENAI_API_KEY_2"}
    selected = manager.select(
        pool, workspace_id="ws-a", credential_available=lambda name: name in available
    )
    assert selected is not None and selected.id == "key-1"

    available = {"OPENAI_API_KEY_1", "OPENAI_API_KEY_2"}
    selected = manager.select(
        pool, workspace_id="ws-b", credential_available=lambda name: name in available
    )
    assert selected is not None and selected.id == "key-1"

    manager.record_failure(pool, "key-1", retryable=True)
    # key-1 is cooling; ws-b falls to key-2, ws-a cannot use key-2 so key-3.
    selected = manager.select(
        pool,
        workspace_id="ws-b",
        credential_available=lambda name: name in {"OPENAI_API_KEY_2", "OPENAI_API_KEY_3"},
    )
    assert selected is not None and selected.id == "key-2"
    selected = manager.select(
        pool,
        workspace_id="ws-a",
        credential_available=lambda name: name in {"OPENAI_API_KEY_2", "OPENAI_API_KEY_3"},
    )
    assert selected is not None and selected.id == "key-3"
    assert (
        manager.select(
            pool,
            workspace_id="ws-a",
            credential_available=lambda name: name == "OPENAI_API_KEY_2",
        )
        is None
    )


def test_rotate_strategy_and_preview_do_not_advance_cursor() -> None:
    pool = parse_key_pools_text(
        """
key_pools:
  - provider: openai
    strategy: rotate
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
      - id: b
        credential: OPENAI_API_KEY_B
      - id: c
        credential: OPENAI_API_KEY_C
"""
    )[0]
    manager = KeyPoolManager(clock=lambda: 0.0)

    def all_available(_name: str) -> bool:
        return True

    preview = manager.select(
        pool, workspace_id=None, credential_available=all_available, advance=False
    )
    assert preview is not None and preview.id == "a"
    selected = [
        manager.select(pool, workspace_id=None, credential_available=all_available)
        for _ in range(5)
    ]
    assert [entry.id for entry in selected if entry is not None] == ["a", "b", "c", "a", "b"]

    # Skipping an unavailable entry still rotates among eligible entries.
    skip_manager = KeyPoolManager(clock=lambda: 0.0)

    def only_ac(name: str) -> bool:
        return name in {"OPENAI_API_KEY_A", "OPENAI_API_KEY_C"}

    ids = [
        skip_manager.select(pool, workspace_id=None, credential_available=only_ac) for _ in range(4)
    ]
    assert [entry.id for entry in ids if entry is not None] == ["a", "c", "a", "c"]


def test_cooldown_expiry_and_health_generations() -> None:
    now = [100.0]
    manager = KeyPoolManager(clock=lambda: now[0])
    pool = parse_key_pools_text(
        """
key_pools:
  - provider: openai
    strategy: fill-first
    cooldown_seconds: 10
    entries:
      - id: a
        credential: OPENAI_API_KEY_A
      - id: b
        credential: OPENAI_API_KEY_B
"""
    )[0]

    def available(_name: str) -> bool:
        return True

    before = manager.snapshot([pool])
    assert before[0]["health_generation"] == 0
    assert before[0]["entries"][0]["health_generation"] == 0

    manager.record_failure(pool, "a", retryable=True)
    snap = manager.snapshot([pool], workspace_id=None)
    assert snap[0]["health_generation"] == 1
    assert snap[0]["entries"][0]["cooling_down"] is True
    assert snap[0]["entries"][0]["failures"] == 1
    assert snap[0]["entries"][0]["health_generation"] == 1
    selected = manager.select(pool, workspace_id=None, credential_available=available)
    assert selected is not None and selected.id == "b"

    # Non-retryable failures increment failures/generation but do not cool down.
    manager.record_failure(pool, "b", retryable=False)
    snap = manager.snapshot([pool])
    assert snap[0]["health_generation"] == 2
    assert snap[0]["entries"][1]["cooling_down"] is False
    assert snap[0]["entries"][1]["failures"] == 1
    selected = manager.select(pool, workspace_id=None, credential_available=available)
    assert selected is not None and selected.id == "b"

    # Cooldown expiry restores key a and increments the generation.
    now[0] = 111.0
    selected = manager.select(pool, workspace_id=None, credential_available=available)
    assert selected is not None and selected.id == "a"
    snap = manager.snapshot([pool])
    assert snap[0]["entries"][0]["cooling_down"] is False
    assert snap[0]["health_generation"] == 3

    # Success clears a cooldown and bumps generation when health changed.
    manager.record_failure(pool, "a", retryable=True)
    gen_before = manager.snapshot([pool])[0]["health_generation"]
    manager.record_success(pool, "a")
    snap = manager.snapshot([pool])
    assert snap[0]["entries"][0]["cooling_down"] is False
    assert snap[0]["entries"][0]["successes"] == 1
    assert snap[0]["health_generation"] == gen_before + 1


def _configure_pool_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    kek = Path.cwd() / "kek.bin"
    generate_kek_file(kek)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "creds.json"))
    monkeypatch.setenv(
        "PROVIDER_KEY_POOLS_JSON",
        json.dumps(
            [
                {
                    "provider": "openai",
                    "strategy": "fill-first",
                    "cooldown_seconds": 60,
                    "entries": [
                        {"id": "key-1", "credential": "OPENAI_API_KEY_1"},
                        {"id": "key-2", "credential": "OPENAI_API_KEY_2"},
                    ],
                }
            ]
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY_1", "first-key")
    monkeypatch.setenv("OPENAI_API_KEY_2", "second-key")
    get_settings.cache_clear()


def test_dispatch_retries_next_pool_entry_and_cools_failed_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_pool_dispatch(monkeypatch)
    calls: list[str] = []
    fail_next = [True]

    class FakeProvider:
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            self.api_key = api_key

        async def chat(self, request: Any) -> ChatResponse:
            calls.append(self.api_key)
            if fail_next[0]:
                fail_next[0] = False
                request_obj = httpx.Request("POST", "https://upstream.test")
                response = httpx.Response(429, request=request_obj)
                raise httpx.HTTPStatusError("rate limited", request=request_obj, response=response)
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
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
    envelope, _used = asyncio.run(
        chat_with_fallback(
            body,
            primary_module="opengateway.providers.openai",
            fallback_module=None,
        )
    )
    assert envelope["choices"][0]["message"]["content"] == "ok"
    assert calls == ["first-key", "second-key"]

    # The failed key is cooling, so the next request stays on key-2.
    calls.clear()
    asyncio.run(
        chat_with_fallback(
            body,
            primary_module="opengateway.providers.openai",
            fallback_module=None,
        )
    )
    assert calls == ["second-key"]

    snapshots = get_credential_service().key_pool_snapshots()
    assert snapshots[0]["provider"] == "openai"
    assert snapshots[0]["health_generation"] >= 1
    entry = next(item for item in snapshots[0]["entries"] if item["id"] == "key-1")
    assert entry["cooling_down"] is True
    assert entry["failures"] == 1
    assert "first-key" not in json.dumps(snapshots)


def test_pool_workspace_scoping_and_http_health_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kek = Path.cwd() / "kek.bin"
    generate_kek_file(kek)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv("CREDENTIAL_KEK_FILE", str(kek))
    monkeypatch.setenv("CREDENTIAL_STORE_PATH", str(Path.cwd() / "creds.json"))
    monkeypatch.setenv(
        "PROVIDER_KEY_POOLS_JSON",
        json.dumps(
            [
                {
                    "provider": "openai",
                    "strategy": "fill-first",
                    "entries": [
                        {
                            "id": "global-key",
                            "credential": "OPENAI_API_KEY_1",
                            "availability": "global",
                        },
                        {
                            "id": "ws-key",
                            "credential": "OPENAI_API_KEY_2",
                            "availability": ["ws-b"],
                        },
                    ],
                }
            ]
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY_2", "second-key")
    monkeypatch.delenv("OPENAI_API_KEY_1", raising=False)
    get_settings.cache_clear()
    service = get_credential_service()
    # Global entry has no credential configured, so only the workspace entry
    # can be selected, and only by ws-b.
    assert (
        service.resolve_provider_credential("opengateway.providers.openai", workspace_id="ws-a")
        is None
    )
    dispatched = service.resolve_provider_credential(
        "opengateway.providers.openai", workspace_id="ws-b"
    )
    assert dispatched is not None
    assert dispatched.api_key == "second-key"
    assert dispatched.pool_entry_id == "ws-key"

    with TestClient(app) as client:
        response = client.get(
            "/admin/v1/provider-key-pools",
            params={"workspace_id": "ws-b"},
            headers=ROOT,
        )
        assert response.status_code == 200
        assert "second-key" not in response.text
        pools = response.json()["pools"]
        assert pools[0]["provider"] == "openai"
        entries = {item["id"]: item for item in pools[0]["entries"]}
        assert entries["global-key"]["available_for_workspace"] is True
        assert entries["ws-key"]["available_for_workspace"] is True
        response_a = client.get(
            "/admin/v1/provider-key-pools",
            params={"workspace_id": "ws-a"},
            headers=ROOT,
        )
        entries_a = {item["id"]: item for item in response_a.json()["pools"][0]["entries"]}
        assert entries_a["ws-key"]["available_for_workspace"] is False
