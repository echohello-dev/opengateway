"""Deterministic guardrails pipeline, admin API, trace and audit tests."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.audit import list_audit_events
from opengateway.config import Settings, get_settings
from opengateway.errors import GuardrailBlockedError, InvalidRequestError
from opengateway.guardrails import (
    apply_stream_output_guardrails,
    parse_rule,
    run_input_guardrails,
    run_output_guardrails,
)
from opengateway.main import app
from opengateway.traces import get_trace
from tests.dialect_utils import configure_route, install_fake_provider

ROOT_KEY = "sk-root-guardrails-secret-1234"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


def _settings(*rules: dict[str, Any], execution: str = "sequential") -> Settings:
    return Settings(
        guardrails=list(rules),
        guardrail_execution=execution,
        root_key=ROOT_KEY,
    )


def _chat_body(content: str = "hello") -> dict[str, Any]:
    return {
        "model": "local-writer",
        "messages": [{"role": "user", "content": content}],
    }


def _response(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "model": "local-writer",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }


class _TraceStub:
    def __init__(self) -> None:
        self.findings: list[dict[str, Any]] = []

    def record_guardrails(self, findings: list[dict[str, Any]]) -> None:
        self.findings.extend(findings)


def test_rule_validation_rejects_bad_plugins_modes_and_patterns() -> None:
    with pytest.raises(InvalidRequestError):
        parse_rule({"id": "x", "stage": "input", "plugin": "nope", "mode": "deny"})
    with pytest.raises(InvalidRequestError):
        parse_rule(
            {
                "id": "x",
                "stage": "input",
                "plugin": "deny_terms",
                "mode": "modify",
                "config": {"terms": ["a"]},
            }
        )
    with pytest.raises(InvalidRequestError):
        parse_rule(
            {
                "id": "x",
                "stage": "input",
                "plugin": "regex_deny",
                "mode": "deny",
                "config": {"patterns": ["["]},
            }
        )
    with pytest.raises(InvalidRequestError):
        parse_rule(
            {
                "id": "bad id!",
                "stage": "input",
                "plugin": "deny_terms",
                "mode": "deny",
                "config": {"terms": ["a"]},
            }
        )
    rule = parse_rule(
        {
            "id": "ok",
            "stage": "output",
            "plugin": "redact_patterns",
            "mode": "modify",
            "config": {"patterns": ["sk-[a-z]+"]},
            "models": ["local-*"],
            "workspaces": ["ws-a"],
            "fail_closed": True,
        }
    )
    assert rule.models == ("local-*",)
    assert rule.fail_closed is True


def test_observe_and_deny_modes_scope_by_workspace_and_model() -> None:
    observe = _settings(
        {
            "id": "observe-secret",
            "stage": "input",
            "plugin": "deny_terms",
            "mode": "observe",
            "config": {"terms": ["secret"]},
        }
    )
    trace = _TraceStub()
    body = _chat_body("my secret value")
    result = run_input_guardrails(
        body, model="local-writer", workspace="ws-a", trace=trace, settings=observe
    )
    assert result == body
    assert trace.findings[0]["action"] == "observed"

    deny = _settings(
        {
            "id": "deny-secret",
            "stage": "input",
            "plugin": "deny_terms",
            "mode": "deny",
            "config": {"terms": ["secret"]},
            "workspaces": ["ws-a"],
            "models": ["local-*"],
        }
    )
    trace = _TraceStub()
    with pytest.raises(GuardrailBlockedError) as info:
        run_input_guardrails(
            body, model="local-writer", workspace="ws-a", trace=trace, settings=deny
        )
    assert info.value.code == "guardrail_blocked"
    assert info.value.status == 403
    assert trace.findings[0]["action"] == "blocked"

    # Different workspace or model scope is skipped.
    run_input_guardrails(body, model="local-writer", workspace="ws-b", settings=deny)
    run_input_guardrails(body, model="other-model", workspace="ws-a", settings=deny)
    run_input_guardrails(body, model="local-writer", workspace=None, settings=deny)


def test_modify_mode_redacts_messages_and_output_deterministically() -> None:
    settings = _settings(
        {
            "id": "redact-key",
            "stage": "input",
            "plugin": "redact_patterns",
            "mode": "modify",
            "config": {"patterns": [r"sk-live-[A-Za-z0-9]+"], "replacement": "[REDACTED]"},
        },
        {
            "id": "redact-output",
            "stage": "output",
            "plugin": "redact_patterns",
            "mode": "modify",
            "config": {"patterns": [r"sk-live-[A-Za-z0-9]+"], "replacement": "[REDACTED]"},
        },
        {
            "id": "truncate",
            "stage": "output",
            "plugin": "max_chars",
            "mode": "modify",
            "config": {"max_chars": 100},
        },
    )
    trace = _TraceStub()
    body = _chat_body('key sk-live-ABC123 and "sk-live-XYZ"')
    modified = run_input_guardrails(
        body, model="local-writer", workspace="ws-a", trace=trace, settings=settings
    )
    content = modified["messages"][0]["content"]
    assert "sk-live-ABC123" not in content
    assert "[REDACTED]" in content
    assert body["messages"][0]["content"].startswith("key sk-live-")  # input untouched

    response = _response("token sk-live-OUTPUT99")
    modified_response = run_output_guardrails(
        response, model="local-writer", workspace="ws-a", trace=trace, settings=settings
    )
    out = modified_response["choices"][0]["message"]["content"]
    assert "sk-live-OUTPUT99" not in out
    assert "[REDACTED]" in out
    assert {item["action"] for item in trace.findings} == {"modified"}


def test_fail_closed_default_and_opt_out_on_plugin_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = {
        "id": "boom",
        "stage": "input",
        "plugin": "deny_terms",
        "mode": "observe",
        "config": {"terms": ["x"]},
    }
    monkeypatch.setattr(
        "opengateway.guardrails._evaluate_texts",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(GuardrailBlockedError):
        run_input_guardrails(_chat_body("x"), model="local-writer", settings=_settings(rule))
    # Explicit opt-out allows the request but still records nothing blocking.
    allowed = run_input_guardrails(
        _chat_body("x"),
        model="local-writer",
        settings=_settings({**rule, "fail_closed": False}),
    )
    assert allowed["messages"][0]["content"] == "x"


def test_parallel_execution_reports_all_observe_findings_and_any_deny() -> None:
    rules = (
        {
            "id": "one",
            "stage": "input",
            "plugin": "deny_terms",
            "mode": "observe",
            "config": {"terms": ["alpha"]},
        },
        {
            "id": "two",
            "stage": "input",
            "plugin": "deny_terms",
            "mode": "observe",
            "config": {"terms": ["beta"]},
        },
    )
    trace = _TraceStub()
    run_input_guardrails(
        _chat_body("alpha beta"),
        model="local-writer",
        trace=trace,
        settings=_settings(*rules, execution="parallel"),
    )
    assert {item["rule_id"] for item in trace.findings} == {"one", "two"}

    deny_rules = (
        rules[0],
        {
            "id": "deny-beta",
            "stage": "input",
            "plugin": "deny_terms",
            "mode": "deny",
            "config": {"terms": ["beta"]},
        },
    )
    with pytest.raises(GuardrailBlockedError):
        run_input_guardrails(
            _chat_body("alpha beta"),
            model="local-writer",
            settings=_settings(*deny_rules, execution="parallel"),
        )


def test_stream_chunk_guardrails_modify_and_deny() -> None:
    chunk = json.dumps(
        {
            "id": "chatcmpl-x",
            "object": "chat.completion.chunk",
            "choices": [
                {"index": 0, "delta": {"content": "key sk-live-123"}, "finish_reason": None}
            ],
        }
    )
    settings = _settings(
        {
            "id": "redact-out",
            "stage": "output",
            "plugin": "redact_patterns",
            "mode": "modify",
            "config": {"patterns": [r"sk-live-\d+"], "replacement": "[R]"},
        }
    )
    guarded, blocked = apply_stream_output_guardrails(
        chunk, model="local-writer", settings=settings
    )
    assert blocked is None
    assert "sk-live-123" not in guarded
    assert "[R]" in guarded

    deny_settings = _settings(
        {
            "id": "deny-forbidden",
            "stage": "output",
            "plugin": "deny_terms",
            "mode": "deny",
            "config": {"terms": ["forbidden"]},
        }
    )
    forbidden_chunk = json.dumps(
        {"choices": [{"index": 0, "delta": {"content": "forbidden"}, "finish_reason": None}]}
    )
    _, blocked = apply_stream_output_guardrails(
        forbidden_chunk, model="local-writer", settings=deny_settings
    )
    assert blocked is not None
    assert blocked.code == "guardrail_blocked"
    # Non-JSON chunks pass through untouched.
    assert apply_stream_output_guardrails(
        "not json", model="local-writer", settings=deny_settings
    ) == (
        "not json",
        None,
    )


def _configure_fastapi(monkeypatch: pytest.MonkeyPatch, **env: str) -> list[Any]:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    configure_route(
        monkeypatch,
        model="local-writer",
        module_name="opengateway.providers.guardfake",
    )
    received = install_fake_provider(
        monkeypatch, "opengateway.providers.guardfake", content="reply sk-live-SECRET99"
    )
    get_settings.cache_clear()
    return received


def test_fastapi_input_output_guardrails_headers_trace_and_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "in-redact",
                    "stage": "input",
                    "plugin": "redact_patterns",
                    "mode": "modify",
                    "config": {"patterns": [r"sk-input-[A-Za-z0-9]+"], "replacement": "[IN]"},
                },
                {
                    "id": "out-redact",
                    "stage": "output",
                    "plugin": "redact_patterns",
                    "mode": "modify",
                    "config": {"patterns": [r"sk-live-[A-Za-z0-9]+"], "replacement": "[OUT]"},
                },
            ]
        ),
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json=_chat_body("my key sk-input-ABC123"),
            headers={**ROOT, "X-Request-Id": "guard-trace-1"},
        )
    assert response.status_code == 200, response.text
    assert "sk-input-ABC123" not in received[0].messages[0]["content"]
    assert "[IN]" in received[0].messages[0]["content"]
    assert response.json()["choices"][0]["message"]["content"] == "reply [OUT]"
    assert response.headers["x-og-tokens-prompt"] == "3"
    assert response.headers["x-og-tokens-completion"] == "2"
    assert response.headers["x-og-tokens-total"] == "5"
    assert "x-og-cost-usd" in response.headers

    trace = get_trace("guard-trace-1")
    assert trace is not None
    assert {item["action"] for item in trace["guardrails"]} == {"modified"}
    assert {item["rule_id"] for item in trace["guardrails"]} == {"in-redact", "out-redact"}
    actions = [event["action"] for event in list_audit_events(limit=20)]
    assert "guardrail.enforced" in actions


def test_fastapi_input_deny_blocks_before_provider_and_traces_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "in-deny",
                    "stage": "input",
                    "plugin": "deny_terms",
                    "mode": "deny",
                    "config": {"terms": ["forbidden"]},
                }
            ]
        ),
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json=_chat_body("this is forbidden"),
            headers={**ROOT, "X-Request-Id": "guard-deny-1"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "guardrail_blocked"
    assert received == []
    trace = get_trace("guard-deny-1")
    assert trace is not None
    assert trace["outcome"] == "error"
    assert trace["error_code"] == "guardrail_blocked"
    assert trace["guardrails"][0]["action"] == "blocked"
    assert any(
        event["action"] == "guardrail.blocked" and event["outcome"] == "denied"
        for event in list_audit_events(limit=20)
    )


def test_fastapi_streaming_output_guardrail_modify_and_deny(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "out-redact",
                    "stage": "output",
                    "plugin": "redact_patterns",
                    "mode": "modify",
                    "config": {"patterns": [r"sk-live-[A-Za-z0-9]+"], "replacement": "[OUT]"},
                }
            ]
        ),
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={**_chat_body("hi"), "stream": True},
            headers=ROOT,
        )
    assert response.status_code == 200
    assert "[OUT]" in response.text
    assert "sk-live-SECRET99" not in response.text

    _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "stream-deny",
                    "stage": "output",
                    "plugin": "deny_terms",
                    "mode": "deny",
                    "config": {"terms": ["sk-live"]},
                }
            ]
        ),
    )
    with TestClient(app) as client:
        denied = client.post(
            "/v1/chat/completions",
            json={**_chat_body("hi"), "stream": True},
            headers=ROOT,
        )
    assert denied.status_code == 200
    assert "guardrail_blocked" in denied.text
    assert "sk-live-SECRET99" not in denied.text


def test_dialect_and_mojo_bridge_apply_input_and_output_guardrails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.mojo_bridge import handle_chat

    received = _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "in-redact",
                    "stage": "input",
                    "plugin": "redact_patterns",
                    "mode": "modify",
                    "config": {"patterns": [r"sk-input-[A-Za-z0-9]+"], "replacement": "[IN]"},
                },
                {
                    "id": "out-deny",
                    "stage": "output",
                    "plugin": "deny_terms",
                    "mode": "deny",
                    "config": {"terms": ["sk-live"]},
                },
            ]
        ),
    )
    with TestClient(app) as client:
        responses = client.post(
            "/v1/responses",
            json={"model": "local-writer", "input": "secret sk-input-ABC123"},
            headers=ROOT,
        )
    assert responses.status_code == 403
    assert responses.json()["error"]["code"] == "guardrail_blocked"
    assert "[IN]" in received[-1].messages[-1]["content"]

    envelope = handle_chat(
        _chat_body("hello sk-input-ABC123"),
        f"Bearer {ROOT_KEY}",
        "opengateway.providers.guardfake",
    )
    assert envelope["status"] == 403
    assert "guardrail_blocked" in envelope["body"]


def test_admin_guardrails_api_crud_validation_and_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    with TestClient(app) as client:
        listed = client.get("/admin/v1/guardrails", headers=ROOT)
        assert listed.status_code == 200
        assert listed.json()["guardrails"] == []
        assert listed.json()["execution"] == "sequential"

        bad = client.post(
            "/admin/v1/guardrails",
            json={
                "id": "bad",
                "stage": "input",
                "plugin": "unknown",
                "mode": "deny",
                "config": {},
            },
            headers=ROOT,
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "invalid_request"

        created = client.post(
            "/admin/v1/guardrails",
            json={
                "id": "admin-redact",
                "stage": "output",
                "plugin": "redact_patterns",
                "mode": "modify",
                "config": {"patterns": ["secret"], "replacement": "[R]"},
            },
            headers=ROOT,
        )
        assert created.status_code == 201, created.text
        assert created.json()["guardrail"]["source"] == "runtime"

        duplicate = client.post(
            "/admin/v1/guardrails",
            json={
                "id": "admin-redact",
                "stage": "output",
                "plugin": "redact_patterns",
                "mode": "modify",
                "config": {"patterns": ["secret"]},
            },
            headers=ROOT,
        )
        assert duplicate.status_code == 400

        patched = client.patch(
            "/admin/v1/guardrails/admin-redact",
            json={"mode": "observe"},
            headers=ROOT,
        )
        assert patched.status_code == 200
        assert patched.json()["guardrail"]["mode"] == "observe"

        fetched = client.get("/admin/v1/guardrails/admin-redact", headers=ROOT)
        assert fetched.status_code == 200
        assert fetched.json()["guardrail"]["id"] == "admin-redact"

        deleted = client.delete("/admin/v1/guardrails/admin-redact", headers=ROOT)
        assert deleted.status_code == 200
        assert client.get("/admin/v1/guardrails/admin-redact", headers=ROOT).status_code == 404

    actions = {event["action"] for event in list_audit_events(limit=50)}
    assert {"guardrail.create", "guardrail.update", "guardrail.delete"} <= actions


def test_config_defined_guardrail_is_read_only_through_admin_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv(
        "GUARDRAILS_JSON",
        json.dumps(
            [
                {
                    "id": "cfg-rule",
                    "stage": "input",
                    "plugin": "deny_terms",
                    "mode": "deny",
                    "config": {"terms": ["x"]},
                }
            ]
        ),
    )
    get_settings.cache_clear()
    with TestClient(app) as client:
        listed = client.get("/admin/v1/guardrails", headers=ROOT)
        assert listed.status_code == 200
        assert listed.json()["guardrails"][0]["source"] == "config"
        denied = client.delete("/admin/v1/guardrails/cfg-rule", headers=ROOT)
        assert denied.status_code == 400
        assert "GUARDRAILS_JSON" in denied.json()["error"]["message"]


def test_mojo_bridge_stream_output_guardrail_denies_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.mojo_bridge import handle_chat_stream

    _configure_fastapi(
        monkeypatch,
        GUARDRAILS_JSON=json.dumps(
            [
                {
                    "id": "mojo-stream-deny",
                    "stage": "output",
                    "plugin": "deny_terms",
                    "mode": "deny",
                    "config": {"terms": ["sk-live"]},
                }
            ]
        ),
    )
    envelope = handle_chat_stream(
        {**_chat_body("hi"), "stream": True},
        f"Bearer {ROOT_KEY}",
        "opengateway.providers.guardfake",
    )
    assert envelope["status"] == 200, envelope
    handle = envelope["handle"]
    frames: list[str] = []
    for _ in range(100):
        code, payload = handle.next_chunk(2.0)
        if code == 2:
            break
        if payload:
            frames.append(payload)
    stream_text = "".join(frames)
    assert "guardrail_blocked" in stream_text
    assert "sk-live-SECRET99" not in stream_text
