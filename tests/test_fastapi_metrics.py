"""FastAPI Prometheus scrape (issue #79)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.metrics import (
    HttpMetricsMiddleware,
    in_flight,
    render_metrics,
    reset_metrics,
)

SampleKey = tuple[str, tuple[tuple[str, str], ...]]


@pytest.fixture(autouse=True)
def _reset_metrics() -> Iterator[None]:
    reset_metrics()
    yield
    reset_metrics()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _samples(text: str) -> dict[SampleKey, float]:
    found: dict[SampleKey, float] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            labels = tuple(sorted(sample.labels.items()))
            found[(sample.name, labels)] = sample.value
    return found


def _value(samples: dict[SampleKey, float], name: str, **labels: str) -> float:
    key = (name, tuple(sorted(labels.items())))
    return samples.get(key, 0.0)


def test_health_is_counted_and_metrics_is_not(client: TestClient) -> None:
    assert client.get("/health").status_code == 200

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    samples = _samples(response.text)
    assert (
        _value(
            samples,
            "opengateway_http_requests_total",
            method="GET",
            path="/health",
            status="200",
        )
        == 1.0
    )
    assert (
        _value(
            samples,
            "opengateway_http_request_duration_seconds_count",
            method="GET",
            path="/health",
        )
        == 1.0
    )
    assert _value(samples, "opengateway_http_requests_in_flight") == 0.0
    assert not any(labels and dict(labels).get("path") == "/metrics" for _, labels in samples)


def test_unmatched_path_uses_a_fixed_label(client: TestClient) -> None:
    response = client.get("/no-such-route")

    assert response.status_code == 404
    samples = _samples(client.get("/metrics").text)
    assert (
        _value(
            samples,
            "opengateway_http_requests_total",
            method="GET",
            path="unmatched",
            status="404",
        )
        == 1.0
    )


def test_client_error_is_not_an_error_counter(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", content=b"{}")

    assert response.status_code == 401
    samples = _samples(client.get("/metrics").text)
    assert (
        _value(
            samples,
            "opengateway_http_requests_total",
            method="POST",
            path="/v1/chat/completions",
            status="401",
        )
        == 1.0
    )
    assert (
        _value(
            samples,
            "opengateway_http_errors_total",
            method="POST",
            path="/v1/chat/completions",
        )
        == 0.0
    )


def test_disabled_metrics_return_404_and_record_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_METRICS", "false")
    get_settings.cache_clear()

    assert client.get("/health").status_code == 200
    disabled = client.get("/metrics")

    assert disabled.status_code == 404
    assert disabled.content == b""
    text, _content_type = render_metrics()
    samples = _samples(text.decode())
    assert (
        _value(
            samples,
            "opengateway_http_requests_total",
            method="GET",
            path="/health",
            status="200",
        )
        == 0.0
    )


def test_in_flight_and_server_error() -> None:
    seen: dict[str, float] = {}
    mini = FastAPI()
    mini.add_middleware(HttpMetricsMiddleware)

    @mini.get("/hold")
    def hold() -> dict[str, bool]:
        seen["in_flight"] = in_flight()
        return {"ok": True}

    @mini.get("/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    with TestClient(mini, raise_server_exceptions=False) as mini_client:
        assert mini_client.get("/hold").status_code == 200
        assert mini_client.get("/boom").status_code == 500

    assert seen["in_flight"] == 1.0
    text, _content_type = render_metrics()
    samples = _samples(text.decode())
    assert (
        _value(
            samples,
            "opengateway_http_requests_total",
            method="GET",
            path="/boom",
            status="500",
        )
        == 1.0
    )
    assert (
        _value(
            samples,
            "opengateway_http_errors_total",
            method="GET",
            path="/boom",
        )
        == 1.0
    )
    assert in_flight() == 0.0
