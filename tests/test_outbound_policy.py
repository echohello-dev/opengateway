"""Central outbound URL/DNS SSRF policy regression tests."""

from __future__ import annotations

import socket

import pytest

from opengateway.config import Settings, get_settings
from opengateway.control_plane import oidc
from opengateway.errors import InvalidRequestError
from opengateway.otel import OtelDestination, OtelExporter, resolve_otel_destinations
from opengateway.outbound import (
    is_public_ip,
    validate_oidc_endpoint,
    validate_outbound_url,
    validate_provider_base_url,
)


def test_outbound_guard_blocks_ssrf_targets() -> None:
    settings = Settings()
    for url in (
        "http://127.0.0.1/x",
        "https://10.0.0.8/x",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/x",
        "https://metadata.google.internal/computeMetadata/v1",
        "https://user:pass@example.com/x",
        "file:///etc/passwd",
        "ftp://example.com/x",
    ):
        with pytest.raises(InvalidRequestError):
            validate_outbound_url(url, settings)


def test_outbound_guard_resolves_once_blocks_mixed_and_pins_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "opengateway.outbound.socket.getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ],
    )
    with pytest.raises(InvalidRequestError, match="private"):
        validate_outbound_url("https://example.com/hook", Settings())

    monkeypatch.setattr(
        "opengateway.outbound.socket.getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    target = validate_outbound_url("https://example.com/hook?x=1", Settings())
    assert target.pin is True
    assert target.resolved_ip == "93.184.216.34"
    assert target.pinned_url == "https://93.184.216.34/hook?x=1"
    assert target.host_header == "example.com"

    # Allowlisting a host does not bypass resolution to private addresses.
    with pytest.raises(InvalidRequestError, match="private"):
        monkeypatch.setattr(
            "opengateway.outbound.socket.getaddrinfo",
            lambda host, port, type=0: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))
            ],
        )
        validate_outbound_url(
            "https://internal.example/hook",
            Settings(outbound_allowed_hosts=["internal.example"]),
        )


def test_outbound_private_override_is_explicit() -> None:
    with pytest.raises(InvalidRequestError):
        validate_provider_base_url("http://127.0.0.1:9100/v1", Settings())
    allowed = Settings(outbound_allow_private_networks=True)
    assert validate_provider_base_url("http://127.0.0.1:9100/v1", allowed) == (
        "http://127.0.0.1:9100/v1"
    )
    target = validate_outbound_url("http://127.0.0.1:9100/hook", allowed)
    assert target.pin is True
    assert target.host == "127.0.0.1"


def test_outbound_https_required_and_unresolved_fail_closed() -> None:
    with pytest.raises(InvalidRequestError, match="https"):
        validate_oidc_endpoint("http://example.com/.well-known/openid-configuration", Settings())
    with pytest.raises(InvalidRequestError, match="resolved"):
        validate_outbound_url(
            "https://no-such-host.invalid/x",
            Settings(),
            resolver=lambda host, port: (_ for _ in ()).throw(socket.gaierror("dns fail")),
        )
    assert is_public_ip("93.184.216.34") is True
    assert is_public_ip("10.0.0.1") is False


def test_oidc_discover_and_jwks_block_private_destinations() -> None:
    config = oidc.OIDCProviderConfig(
        provider_id="default",
        preset="generic",
        display_name="Test",
        issuer="http://127.0.0.1:9999/issuer",
        client_id="client",
        client_secret=None,
        redirect_uri="http://testserver/admin/v1/sso/callback",
        scopes=("openid",),
        groups_claim="groups",
    )
    with pytest.raises(oidc.OIDCError):
        oidc.discover(config)

    discovery = oidc.OIDCDiscovery(
        issuer="https://issuer.example",
        authorization_endpoint="https://issuer.example/authorize",
        token_endpoint="https://issuer.example/token",
        jwks_uri="http://169.254.169.254/jwks",
    )
    with pytest.raises(oidc.OIDCError):
        oidc.fetch_jwks(discovery=discovery, config=config)


def test_oidc_explicit_endpoints_are_validated() -> None:
    config = oidc.OIDCProviderConfig(
        provider_id="default",
        preset="generic",
        display_name="Test",
        issuer="https://issuer.example",
        client_id="client",
        client_secret=None,
        redirect_uri="http://testserver/admin/v1/sso/callback",
        scopes=("openid",),
        groups_claim="groups",
        authorization_endpoint="https://issuer.example/authorize",
        token_endpoint="http://169.254.169.254/token",
        jwks_uri="https://issuer.example/jwks",
    )
    with pytest.raises(oidc.OIDCError):
        oidc.discover(config)


def test_otlp_destinations_block_private_without_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    get_settings.cache_clear()
    assert resolve_otel_destinations() == []

    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", "1")
    get_settings.cache_clear()
    destinations = resolve_otel_destinations()
    assert [item.name for item in destinations] == ["collector"]
    assert destinations[0].endpoint == "http://127.0.0.1:4318/v1/traces"


def test_otlp_send_revalidates_and_refuses_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = OtelExporter(max_inflight=1, timeout=0.2)
    destination = OtelDestination(
        name="bad",
        endpoint="http://127.0.0.1:4318/v1/traces",
        headers={},
        service_name="test",
    )
    monkeypatch.delenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", raising=False)
    get_settings.cache_clear()
    exporter._send(destination, b"{}")
    assert exporter.stats()["failed"] == 1
    assert exporter.stats()["sent"] == 0
    exporter.close(wait=False)


def test_provider_base_url_policy_applies_in_catalogue_and_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opengateway.catalogue import resolve_provider_base_url_for_module

    with pytest.raises(InvalidRequestError):
        resolve_provider_base_url_for_module(
            "opengateway.providers.openai",
            Settings(openai_base_url="http://10.0.0.4/v1"),
        )
    assert (
        resolve_provider_base_url_for_module(
            "opengateway.providers.openai",
            Settings(openai_base_url="http://upstream.test/v1"),
        )
        == "http://upstream.test/v1"
    )
    assert (
        resolve_provider_base_url_for_module(
            "opengateway.providers.openai",
            Settings(
                openai_base_url="http://127.0.0.1:8000/v1",
                outbound_allow_private_networks=True,
            ),
        )
        == "http://127.0.0.1:8000/v1"
    )
