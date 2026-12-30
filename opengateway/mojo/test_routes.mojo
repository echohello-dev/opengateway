"""Tests for opengateway.mojo.routes route classifier.

Run with ``mojo run opengateway/mojo/test_routes.mojo``.
"""
from std.testing import assert_equal, assert_true

from opengateway.mojo.routes import (
    ROUTE_CHAT_COMPLETIONS,
    ROUTE_DIALECT,
    ROUTE_FASTAPI,
    ROUTE_HEALTH,
    ROUTE_LIMITS,
    ROUTE_METRICS,
    ROUTE_NOT_FOUND,
    classify_path,
    is_safe_request_id,
    metrics_enabled,
)


def test_health_and_metrics() raises:
    assert_equal(classify_path("/health"), ROUTE_HEALTH)
    assert_equal(classify_path("/health?verbose=1"), ROUTE_HEALTH)
    assert_equal(classify_path("/metrics"), ROUTE_METRICS)


def test_chat_and_limits() raises:
    assert_equal(classify_path("/v1/chat/completions"), ROUTE_CHAT_COMPLETIONS)
    assert_equal(
        classify_path("/v1/chat/completions?x=1"), ROUTE_CHAT_COMPLETIONS
    )
    assert_equal(classify_path("/v1/limits"), ROUTE_LIMITS)
    assert_equal(classify_path("/v1/limits?scope=key"), ROUTE_LIMITS)


def test_dialect_paths() raises:
    assert_equal(classify_path("/v1/responses"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/responses/resp_123"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/messages"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/messages/count_tokens"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/models"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/models/openai/gpt-4o-mini"), ROUTE_DIALECT)
    assert_equal(
        classify_path("/v1/models/gpt-4o:streamGenerateContent?alt=sse"),
        ROUTE_DIALECT,
    )
    assert_equal(
        classify_path("/upload/v1beta/files?uploadType=multipart"),
        ROUTE_DIALECT,
    )
    assert_equal(classify_path("/v1/files"), ROUTE_DIALECT)
    assert_equal(classify_path("/v1/files/files/abc"), ROUTE_DIALECT)


def test_management_paths_go_to_fastapi_bridge() raises:
    assert_equal(classify_path("/dashboard"), ROUTE_FASTAPI)
    assert_equal(classify_path("/dashboard/"), ROUTE_FASTAPI)
    assert_equal(classify_path("/dashboard/assets/app.js"), ROUTE_FASTAPI)
    assert_equal(classify_path("/admin/v1/me"), ROUTE_FASTAPI)
    assert_equal(classify_path("/admin/v1/workspaces?limit=10"), ROUTE_FASTAPI)
    assert_equal(classify_path("/observability/traces"), ROUTE_FASTAPI)
    assert_equal(classify_path("/scim/v2/Users"), ROUTE_FASTAPI)
    assert_equal(classify_path("/v1/alerts"), ROUTE_FASTAPI)
    assert_equal(classify_path("/v1/alerts/read-all"), ROUTE_FASTAPI)
    assert_equal(classify_path("/v1/routers/r1/explain"), ROUTE_FASTAPI)
    assert_equal(classify_path("/openapi.json"), ROUTE_FASTAPI)
    assert_equal(classify_path("/docs"), ROUTE_FASTAPI)
    assert_equal(classify_path("/redoc"), ROUTE_FASTAPI)


def test_unknown_path_falls_back() raises:
    assert_equal(classify_path("/no-such-route"), ROUTE_NOT_FOUND)
    assert_equal(classify_path("/healthz"), ROUTE_NOT_FOUND)
    assert_equal(classify_path("/admin/v2/me"), ROUTE_NOT_FOUND)


def test_request_id_validation() raises:
    assert_true(is_safe_request_id("abc-123"))
    assert_true(is_safe_request_id("req_1.2:3+4/5=6"))
    assert_equal(is_safe_request_id(""), False)
    assert_equal(is_safe_request_id("bad id"), False)
    assert_equal(is_safe_request_id("x" * 129), False)
    assert_equal(is_safe_request_id("snowman-\u2603"), False)


def test_metrics_enabled_parsing() raises:
    assert_true(metrics_enabled(""))
    assert_true(metrics_enabled("true"))
    assert_true(metrics_enabled("1"))
    assert_equal(metrics_enabled("false"), False)
    assert_equal(metrics_enabled("0"), False)
    assert_equal(metrics_enabled("NO"), False)


def main() raises:
    test_health_and_metrics()
    test_chat_and_limits()
    test_dialect_paths()
    test_management_paths_go_to_fastapi_bridge()
    test_unknown_path_falls_back()
    test_request_id_validation()
    test_metrics_enabled_parsing()
    print("opengateway.mojo.routes: all 7 test groups passed")
