"""Budget alerts, inbox visibility, channels and delivery retries (#136)."""

from __future__ import annotations

import json
import socketserver
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.alerts import (
    Actor,
    _connection_slot,
    alert_visibility,
    create_channel,
    delete_channel,
    evaluate_alerts,
    list_deliveries,
    list_visible_alerts,
    mark_alert_read,
    process_due_deliveries,
    reset_delivery_state,
    unread_count,
)
from opengateway.alerts import test_send as send_test_alert
from opengateway.budgets import (
    SpendRecord,
    create_budget,
    get_store,
    now_iso,
    update_budget,
)
from opengateway.config import get_settings
from opengateway.errors import GatewayError, RateLimitedError
from opengateway.main import app

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture(autouse=True)
def _reset() -> Any:
    get_settings.cache_clear()
    reset_delivery_state()
    yield
    get_settings.cache_clear()
    reset_delivery_state()


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _spend(
    cost: float,
    *,
    occurred_at: datetime,
    key_id: str = "vk_test",
    workspace_id: str | None = "ws-1",
    org_id: str | None = "org-1",
) -> None:
    get_store().insert_spend(
        SpendRecord(
            id=f"spend_{cost}_{occurred_at.timestamp()}",
            occurred_at=_ts(occurred_at),
            accepted_at=_ts(occurred_at),
            key_id=key_id,
            person_id="user-1",
            model="local-writer",
            workspace_id=workspace_id,
            org_id=org_id,
            groups=(),
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost_usd=cost,
            priced=True,
        )
    )


def _insert_alert(
    *,
    alert_id: str,
    scope: str,
    created_at: str,
    key_id: str | None = None,
    person_id: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    budget_id: str = "bgt_manual",
    target: str | None = None,
) -> None:
    get_store().insert_alert(
        {
            "id": alert_id,
            "budget_id": budget_id,
            "scope": scope,
            "target": target,
            "window": "day",
            "period_key": "day:2026-12-31",
            "window_start": "2026-12-31T00:00:00.000000Z",
            "window_end": "2027-01-01T00:00:00.000000Z",
            "resets_at": "2027-01-01T00:00:00.000000Z",
            "thresholds": [80.0],
            "threshold_percent": 80.0,
            "limit_usd": 100.0,
            "spent_usd": 80.0,
            "message": "budget alert",
            "key_id": key_id,
            "person_id": person_id,
            "model": None,
            "workspace_id": workspace_id,
            "org_id": org_id,
            "groups": [],
            "created_at": created_at,
        }
    )


# ── Threshold crossings, grouping and limit changes ─────────────────────────


def test_thresholds_group_once_per_threshold_per_period() -> None:
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    budget = create_budget(
        scope="key",
        target="vk_test",
        limit_usd=100.0,
        window="day",
        thresholds=[50, 80, 100],
        now=now,
    )
    _spend(85.0, occurred_at=now)

    created = evaluate_alerts(now=now)
    assert len(created) == 1
    alert = created[0]
    assert alert["budget_id"] == budget.id
    assert alert["thresholds"] == [50.0, 80.0]
    assert alert["threshold_percent"] == 80.0
    assert alert["spent_usd"] == 85.0
    assert alert["limit_usd"] == 100.0

    assert evaluate_alerts(now=now) == []

    _spend(20.0, occurred_at=now + timedelta(minutes=1))
    created_second = evaluate_alerts(now=now + timedelta(minutes=2))
    assert len(created_second) == 1
    assert created_second[0]["thresholds"] == [100.0]
    assert evaluate_alerts(now=now + timedelta(minutes=3)) == []


def test_limit_raise_keeps_reported_thresholds_and_lower_re_alerts() -> None:
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    budget = create_budget(
        scope="key",
        target="vk_test",
        limit_usd=100.0,
        window="day",
        thresholds=[50, 80, 100],
        now=now,
    )
    _spend(85.0, occurred_at=now)
    first = evaluate_alerts(now=now)
    assert first[0]["thresholds"] == [50.0, 80.0]

    update_budget(budget.id, limit_usd=200.0, now=now)
    assert evaluate_alerts(now=now) == []

    # 85% of the raised limit: previously reported 50/80 are not re-alerted.
    _spend(85.0, occurred_at=now + timedelta(minutes=1))
    assert evaluate_alerts(now=now + timedelta(minutes=2)) == []

    # Crossing the beyond-previously-reported 100% threshold alerts.
    _spend(45.0, occurred_at=now + timedelta(minutes=3))
    raised = evaluate_alerts(now=now + timedelta(minutes=4))
    assert len(raised) == 1
    assert raised[0]["thresholds"] == [100.0]
    assert raised[0]["limit_usd"] == 200.0

    # Lowering the limit below current spend re-alerts crossed thresholds once.
    update_budget(budget.id, limit_usd=100.0, now=now + timedelta(minutes=5))
    lowered = evaluate_alerts(now=now + timedelta(minutes=6))
    assert len(lowered) == 1
    assert 100.0 in lowered[0]["thresholds"]
    assert evaluate_alerts(now=now + timedelta(minutes=7)) == []


def test_alert_only_budget_generates_threshold_alerts() -> None:
    now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    create_budget(
        scope="key",
        target="vk_test",
        limit_usd=10.0,
        window="day",
        on_limit="alert",
        thresholds=[50],
        now=now,
    )
    _spend(6.0, occurred_at=now)
    created = evaluate_alerts(now=now)
    assert len(created) == 1
    assert created[0]["thresholds"] == [50.0]


# ── Visibility matrix and inbox ─────────────────────────────────────────────


def test_role_visibility_matrix_and_redaction() -> None:
    org_alert = {
        "scope": "organisation",
        "org_id": "org-1",
        "workspace_id": None,
        "key_id": None,
        "person_id": None,
    }
    workspace_alert = {
        "scope": "workspace",
        "org_id": "org-1",
        "workspace_id": "ws-1",
        "key_id": None,
        "person_id": None,
    }
    key_alert = {
        "scope": "key",
        "org_id": "org-1",
        "workspace_id": "ws-1",
        "key_id": "vk_dev",
        "person_id": None,
    }
    person_alert = {
        "scope": "person",
        "org_id": "org-1",
        "workspace_id": "ws-1",
        "key_id": None,
        "person_id": "user-1",
    }

    admin = Actor(id="root", role="admin")
    finance = Actor(id="fin", role="finance")
    workspace_admin = Actor(id="wa", role="workspace_admin", workspace_id="ws-1", org_id="org-1")
    developer = Actor(
        id="dev",
        role="workspace_developer",
        key_id="vk_dev",
        person_id="user-1",
        workspace_id="ws-1",
        org_id="org-1",
    )
    viewer = Actor(id="view", role="viewer", workspace_id="ws-1", org_id="org-1")

    for alert in (org_alert, workspace_alert, key_alert, person_alert):
        assert alert_visibility(admin, alert) == (True, True)
        assert alert_visibility(finance, alert) == (True, True)

    assert alert_visibility(workspace_admin, org_alert) == (False, False)
    assert alert_visibility(workspace_admin, workspace_alert) == (True, True)
    assert alert_visibility(workspace_admin, key_alert) == (True, True)

    assert alert_visibility(developer, key_alert) == (True, True)
    assert alert_visibility(developer, person_alert) == (True, True)
    assert alert_visibility(developer, workspace_alert) == (False, False)
    assert alert_visibility(developer, org_alert) == (False, False)

    assert alert_visibility(viewer, workspace_alert) == (True, False)
    assert alert_visibility(viewer, org_alert) == (True, False)


def test_inbox_unread_per_actor_read_state_and_retention() -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    _insert_alert(
        alert_id="alr_current",
        scope="key",
        key_id="vk_dev",
        workspace_id="ws-1",
        org_id="org-1",
        created_at=_ts(now - timedelta(minutes=5)),
    )
    _insert_alert(
        alert_id="alr_old_read",
        scope="key",
        key_id="vk_dev",
        workspace_id="ws-1",
        org_id="org-1",
        created_at=_ts(now - timedelta(days=40)),
    )
    _insert_alert(
        alert_id="alr_expired",
        scope="key",
        key_id="vk_dev",
        workspace_id="ws-1",
        org_id="org-1",
        created_at=_ts(now - timedelta(days=200)),
    )
    admin = Actor(id="root", role="admin")
    developer = Actor(
        id="vk_dev",
        role="workspace_developer",
        key_id="vk_dev",
        person_id="user-1",
        workspace_id="ws-1",
        org_id="org-1",
    )

    admin_alerts = list_visible_alerts(admin, now=now)
    assert [item["id"] for item in admin_alerts] == ["alr_current", "alr_old_read"]
    assert admin_alerts[0]["read"] is False
    assert admin_alerts[1]["read"] is True  # older than 30 days treated as read
    assert unread_count(admin, now=now) == 1

    dev_alerts = list_visible_alerts(developer, now=now)
    assert [item["id"] for item in dev_alerts] == ["alr_current", "alr_old_read"]
    assert unread_count(developer, now=now) == 1

    marked = mark_alert_read("alr_current", developer, now=now)
    assert marked["read"] is True
    assert unread_count(developer, now=now) == 0
    # Per-actor read state: admin still has the alert unread.
    assert unread_count(admin, now=now) == 1


def test_inbox_http_endpoints_and_read_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    _insert_alert(
        alert_id="alr_http",
        scope="key",
        key_id="root",
        created_at=now_iso(),
    )
    with TestClient(app) as client:
        unread = client.get("/v1/alerts/unread-count", headers=ROOT)
        assert unread.status_code == 200
        assert unread.json()["unread_count"] == 1

        listed = client.get("/admin/v1/alerts", headers=ROOT)
        assert listed.status_code == 200
        body = listed.json()
        assert body["count"] == 1
        assert body["unread_count"] == 1
        assert body["alerts"][0]["id"] == "alr_http"

        read = client.post("/v1/alerts/alr_http/read", headers=ROOT)
        assert read.status_code == 200
        assert read.json()["alert"]["read"] is True
        assert client.get("/v1/alerts/unread-count", headers=ROOT).json()["unread_count"] == 0

        _insert_alert(
            alert_id="alr_http_2",
            scope="key",
            key_id="root",
            created_at=now_iso(),
        )
        all_read = client.post("/admin/v1/alerts/read-all", headers=ROOT)
        assert all_read.status_code == 200
        assert all_read.json()["marked"] == 1


def test_alert_retention_cleanup_deletes_older_than_180_days() -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    _insert_alert(
        alert_id="alr_ancient",
        scope="key",
        key_id="vk_test",
        created_at=_ts(now - timedelta(days=200)),
    )
    evaluate_alerts(now=now)
    assert get_store().get_alert("alr_ancient") is None


# ── Delivery channels, fakes and retries ────────────────────────────────────


class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.wfile.write(b"220 localhost smtp sink\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            upper = line.upper()
            if upper.startswith((b"EHLO", b"HELO")):
                self.wfile.write(b"250-localhost\r\n250 OK\r\n")
            elif upper.startswith((b"MAIL", b"RCPT")):
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith(b"DATA"):
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                chunks: list[bytes] = []
                while True:
                    data_line = self.rfile.readline()
                    if not data_line or data_line in (b".\r\n", b".\n"):
                        break
                    chunks.append(data_line)
                message = b"".join(chunks).decode("utf-8", errors="replace")
                self.server.messages.append(message)  # type: ignore[attr-defined]
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith(b"QUIT"):
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"250 OK\r\n")


class _SMTPSink:
    def __init__(self) -> None:
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SMTPHandler)
        self.server.daemon_threads = True
        self.server.messages = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def messages(self) -> list[str]:
        return self.server.messages  # type: ignore[attr-defined]

    def __enter__(self) -> _SMTPSink:
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _SlackState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.fail_count = 0
        self.lock = threading.Lock()


class _SlackHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw.decode("utf-8", errors="replace")}
        state: _SlackState = self.server.state  # type: ignore[attr-defined]
        with state.lock:
            state.requests.append(payload)
            should_fail = state.fail_count > 0
            if should_fail:
                state.fail_count -= 1
        if should_fail:
            self.send_response(500)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": false}')
            return
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')


class _SlackStub:
    def __init__(self, fail_count: int = 0) -> None:
        self.state = _SlackState()
        self.state.fail_count = fail_count
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _SlackHandler)
        self.server.daemon_threads = True
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/hook"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.state.requests

    def __enter__(self) -> _SlackStub:
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def test_smtp_env_test_send_rate_limit_and_alert_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    with _SMTPSink() as sink:
        monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
        monkeypatch.setenv("SMTP_PORT", str(sink.port))
        monkeypatch.setenv("SMTP_USE_TLS", "false")
        monkeypatch.setenv("SMTP_FROM", "alerts@example.com")
        monkeypatch.setenv("ALERT_EMAIL_TO", "ops@example.com")
        monkeypatch.setenv("ALERT_TEST_SEND_COOLDOWN_SECONDS", "30")
        get_settings.cache_clear()

        with TestClient(app) as client:
            sent = client.post(
                "/admin/v1/alerts/test-send",
                headers=ROOT,
                json={"kind": "email", "to": "ops@example.com"},
            )
            assert sent.status_code == 200
            assert sent.json()["sent"] is True
            assert len(sink.messages) == 1
            assert "OpenGateway alert test send" in sink.messages[0]

            limited = client.post(
                "/admin/v1/alerts/test-send",
                headers=ROOT,
                json={"kind": "email", "to": "ops@example.com"},
            )
            assert limited.status_code == 429
            assert limited.headers["retry-after"] >= "1"

        # Threshold crossing delivers through the SMTP env channel.
        now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        create_budget(
            scope="key",
            target="vk_test",
            limit_usd=100.0,
            window="day",
            thresholds=[50],
            now=now,
        )
        _spend(60.0, occurred_at=now)
        created = evaluate_alerts(now=now)
        assert len(created) == 1
        deliveries = list_deliveries(alert_id=created[0]["id"])
        assert len(deliveries) == 1
        assert deliveries[0]["status"] == "sent"
        assert deliveries[0]["channel_kind"] == "email"
        assert len(sink.messages) == 2
        assert "Spent $60.000000 of $100.000000 limit." in sink.messages[1]


def test_slack_test_send_and_failed_delivery_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    monkeypatch.setenv("ALERT_DELIVERY_BACKOFF_SECONDS", "5")
    get_settings.cache_clear()
    with _SlackStub(fail_count=1) as stub:
        with TestClient(app) as client:
            sent = client.post(
                "/admin/v1/alert-channels/test-send",
                headers=ROOT,
                json={"kind": "slack", "webhook_url": stub.url},
            )
            # The stub fails the first request; test-send surfaces the failure.
            assert sent.status_code == 502
            assert sent.json()["error"]["code"] == "upstream_error"
        stub.state.fail_count = 0
        with TestClient(app) as client:
            sent = client.post(
                "/admin/v1/alert-channels/test-send",
                headers=ROOT,
                json={"kind": "slack", "webhook_url": stub.url},
            )
            assert sent.status_code == 429  # cooldown still active

        reset_delivery_state()
        monkeypatch.setenv("SLACK_WEBHOOK_URL", stub.url)
        get_settings.cache_clear()
        # Forced processing uses the wall clock for the retry window, so a
        # pinned date expires a day later.
        now = datetime.now(UTC)
        budget = create_budget(
            scope="key",
            target="vk_test",
            limit_usd=100.0,
            window="day",
            thresholds=[50],
            now=now,
        )
        _spend(60.0, occurred_at=now)
        # Make the first delivery attempt fail, then succeed on retry.
        stub.state.fail_count = 1
        created = evaluate_alerts(now=now)
        assert len(created) == 1
        delivery_id = list_deliveries(alert_id=created[0]["id"])[0]["id"]
        failed = list_deliveries(alert_id=created[0]["id"])[0]
        assert failed["status"] == "failed"
        assert failed["attempts"] == 1
        assert failed["last_error"]
        assert failed["next_attempt_at"] is not None

        with TestClient(app) as client:
            history = client.get(
                f"/admin/v1/alert-deliveries?alert_id={created[0]['id']}",
                headers=ROOT,
            )
            assert history.status_code == 200
            assert history.json()["deliveries"][0]["status"] == "failed"

            processed = client.post("/admin/v1/alert-deliveries/process?force=true", headers=ROOT)
            assert processed.status_code == 200
            assert processed.json()["count"] >= 1

        succeeded = list_deliveries(alert_id=created[0]["id"])[0]
        assert succeeded["id"] == delivery_id
        assert succeeded["status"] == "sent"
        assert succeeded["attempts"] == 2
        assert succeeded["sent_at"] is not None
        assert budget.id == created[0]["budget_id"]
        assert len(stub.requests) >= 2


def test_failed_delivery_retries_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    monkeypatch.setenv("ALERT_DELIVERY_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("ALERT_DELIVERY_BACKOFF_SECONDS", "1")
    monkeypatch.setenv("ALERT_TEST_SEND_COOLDOWN_SECONDS", "0")
    get_settings.cache_clear()
    with _SlackStub(fail_count=100) as stub:
        channel = create_channel(
            name="failing",
            kind="slack",
            config={"webhook_url": stub.url},
        )
        now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        create_budget(
            scope="key",
            target="vk_test",
            limit_usd=100.0,
            window="day",
            thresholds=[50],
            now=now,
        )
        _spend(60.0, occurred_at=now)
        created = evaluate_alerts(now=now)
        delivery = list_deliveries(alert_id=created[0]["id"])[0]
        assert delivery["channel_id"] == channel["id"]
        assert delivery["status"] == "failed"
        assert delivery["attempts"] == 1
        process_due_deliveries(force=True, now=now + timedelta(minutes=1))
        final = list_deliveries(alert_id=created[0]["id"])[0]
        assert final["status"] == "failed"
        assert final["attempts"] == 2
        assert final["next_attempt_at"] is None
        assert process_due_deliveries(force=True, now=now + timedelta(minutes=2)) == []
        assert len(stub.requests) == 2


def test_channel_secrets_are_never_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    secret_url = "https://hooks.slack.com/services/SECRET/TOKEN/ABC"
    with TestClient(app) as client:
        created = client.post(
            "/admin/v1/alert-channels",
            headers=ROOT,
            json={
                "name": "ops-slack",
                "kind": "slack",
                "webhook_url": secret_url,
            },
        )
        assert created.status_code == 201
        assert secret_url not in created.text
        assert "webhook_url" not in created.text
        channel_id = created.json()["channel"]["id"]
        assert created.json()["channel"]["has_secrets"] is True

        listed = client.get("/admin/v1/alert-channels", headers=ROOT)
        assert secret_url not in listed.text
        fetched = client.get(f"/admin/v1/alert-channels/{channel_id}", headers=ROOT)
        assert secret_url not in fetched.text

        email = client.post(
            "/admin/v1/alert-channels",
            headers=ROOT,
            json={
                "name": "ops-email",
                "kind": "email",
                "config": {"to": "ops@example.com", "password": "hunter2"},
            },
        )
        assert email.status_code == 201
        assert "hunter2" not in email.text
        assert "password" not in email.text

        deleted = client.delete(f"/admin/v1/alert-channels/{channel_id}", headers=ROOT)
        assert deleted.status_code == 200


def test_per_recipient_visibility_filtering_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    get_settings.cache_clear()
    with _SlackStub() as stub:
        channel_admin = create_channel(
            name="admin",
            kind="slack",
            config={"webhook_url": stub.url},
            recipient_role="admin",
        )
        channel_workspace_admin = create_channel(
            name="ws-admin",
            kind="slack",
            config={"webhook_url": stub.url},
            recipient_role="workspace_admin",
            workspace_id="ws-1",
        )
        channel_viewer = create_channel(
            name="viewer",
            kind="slack",
            config={"webhook_url": stub.url},
            recipient_role="viewer",
            workspace_id="ws-1",
            org_id="org-1",
        )
        now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        create_budget(
            scope="organisation",
            target="org-1",
            limit_usd=100.0,
            window="day",
            thresholds=[50],
            now=now,
        )
        _spend(60.0, occurred_at=now)
        created = evaluate_alerts(now=now)
        deliveries = list_deliveries(alert_id=created[0]["id"])
        channel_ids = {item["channel_id"] for item in deliveries}
        assert channel_admin["id"] in channel_ids
        assert channel_viewer["id"] in channel_ids
        assert channel_workspace_admin["id"] not in channel_ids

        by_channel = {item["channel_id"]: item for item in deliveries}
        assert by_channel[channel_admin["id"]]["redacted"] is False
        assert by_channel[channel_viewer["id"]]["redacted"] is True
        texts = [request.get("text", "") for request in stub.requests]
        assert any("Spent $60.000000" in text for text in texts)
        assert any("Amounts are restricted" in text for text in texts)

        delete_channel(channel_admin["id"])
        delete_channel(channel_workspace_admin["id"])
        delete_channel(channel_viewer["id"])


def test_max_delivery_connection_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALERT_MAX_CONNECTIONS", "1")
    get_settings.cache_clear()
    settings = get_settings()
    captured: GatewayError | None = None
    with _connection_slot(settings):
        try:
            with _connection_slot(settings):
                pass
        except GatewayError as exc:
            captured = exc
    assert captured is not None
    assert captured.code == "upstream_error"


def test_test_send_direct_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALERT_ALLOW_PRIVATE_WEBHOOKS", "1")
    monkeypatch.setenv("ALERT_TEST_SEND_COOLDOWN_SECONDS", "10")
    get_settings.cache_clear()
    with _SlackStub() as stub:
        moment = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        first = send_test_alert("actor-1", kind="slack", webhook_url=stub.url, now=moment)
        assert first["sent"] is True
        with pytest.raises(RateLimitedError):
            send_test_alert(
                "actor-1",
                kind="slack",
                webhook_url=stub.url,
                now=moment + timedelta(seconds=1),
            )
        second = send_test_alert(
            "actor-1",
            kind="slack",
            webhook_url=stub.url,
            now=moment + timedelta(seconds=11),
        )
        assert second["sent"] is True
