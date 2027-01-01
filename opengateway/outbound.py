"""Central outbound destination policy (SSRF-safe URL/DNS validation).

Used by every operator-configured outbound target: alert webhooks, OIDC
discovery/JWKS/token/userinfo endpoints, OTLP exporters and provider/custom
model base URLs.

Default policy:

* only ``http``/``https`` URLs without embedded credentials or control
  characters
* resolve the hostname once and reject any loopback, private, link-local,
  metadata, CGNAT, multicast, reserved or unspecified address
* optional HTTPS requirement and host allowlist per purpose
* ``OUTBOUND_ALLOW_PRIVATE_NETWORKS=1`` (or the legacy
  ``ALERT_ALLOW_PRIVATE_WEBHOOKS=1`` for alert webhooks) is the explicit
  local/test override
* validated public targets include a pinned IP URL + Host header so callers
  connect to the exact address that was checked (SSRF/DNS-rebinding guard)
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from opengateway.config import Settings, get_settings
from opengateway.errors import InvalidRequestError

# Hostnames that are always metadata/SSRF hazards regardless of DNS.
BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "169.254.169.254",
        "fd00:ec2::254",
    }
)


@dataclass(frozen=True, slots=True)
class OutboundTarget:
    """Validated destination with a pinned IP for the outbound connection."""

    url: str
    pinned_url: str
    host: str
    host_header: str
    port: int
    resolved_ip: str | None
    pin: bool
    https: bool


def is_public_ip(address: str) -> bool:
    """Return True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    ):
        return False
    return bool(ip.is_global)


def _normalize_allowed_hosts(
    extra: Iterable[str] | None,
    settings: Settings,
) -> set[str]:
    hosts: set[str] = set()
    for source in (extra or (), settings.outbound_allowed_hosts):
        for item in source:
            host = str(item).strip().lower().rstrip(".")
            if host:
                hosts.add(host)
    return hosts


def validate_outbound_url(
    url: str,
    settings: Settings | None = None,
    *,
    purpose: str = "outbound",
    field_name: str = "url",
    allowed_hosts: Iterable[str] | None = None,
    require_allowed_host: bool = False,
    allow_private: bool = False,
    allow_unresolved: bool = False,
    allow_unresolved_hosts: Iterable[str] | None = None,
    require_https: bool = False,
    host_port_rules: Mapping[str, int] | None = None,
    resolver: Callable[[str, int], Any] | None = None,
) -> OutboundTarget:
    """Validate and resolve an outbound URL according to the shared policy."""
    resolved_settings = settings or get_settings()
    raw = str(url or "").strip()
    if not raw:
        raise InvalidRequestError(f"{field_name} is required")
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise InvalidRequestError(f"{field_name} is not a valid URL")
    try:
        parts = urlsplit(raw)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise InvalidRequestError(f"{field_name} is not a valid URL") from exc
    if not (1 <= port <= 65535):
        raise InvalidRequestError(f"{field_name} has an invalid port")
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise InvalidRequestError(f"{field_name} must use http or https")
    if parts.username is not None or parts.password is not None:
        raise InvalidRequestError(f"{field_name} must not include credentials")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise InvalidRequestError(f"{field_name} must include a host")
    if any(ch.isspace() or ord(ch) < 32 for ch in host):
        raise InvalidRequestError(f"{field_name} host is invalid")
    if host in BLOCKED_HOSTNAMES:
        raise InvalidRequestError(f"{purpose} destination host is not allowed")

    private_override = bool(allow_private or resolved_settings.outbound_allow_private_networks)
    allowed = _normalize_allowed_hosts(allowed_hosts, resolved_settings)
    host_allowed = host in allowed
    if require_allowed_host and not private_override and not host_allowed:
        raise InvalidRequestError(
            f"{field_name} host {host!r} is not allowed; configure an explicit allowlist"
        )
    if require_https and not private_override and scheme != "https":
        raise InvalidRequestError(f"{field_name} must use https")
    if host_port_rules and host in host_port_rules:
        required_port = int(host_port_rules[host])
        if port != required_port:
            raise InvalidRequestError(f"{field_name} for {host} must use port {required_port}")

    unresolved_ok = {
        item.strip().lower().rstrip(".") for item in (allow_unresolved_hosts or ()) if item
    }
    resolved_ip: str | None = None
    dns_failed = False
    infos: Any
    try:
        if resolver is not None:
            infos = resolver(host, port)
        else:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        infos = []
        dns_failed = True
        if not (allow_unresolved or host in unresolved_ok):
            raise InvalidRequestError(f"{field_name} host could not be resolved: {host}") from exc
    addresses: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if not private_override and not is_public_ip(addr):
            raise InvalidRequestError(
                f"{purpose} destination resolves to a private, loopback, link-local "
                "or metadata address"
            )
        if addr not in addresses:
            addresses.append(addr)
    if addresses:
        resolved_ip = addresses[0]

    host_header = parts.netloc
    if resolved_ip is not None:
        ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
        default_port = 443 if scheme == "https" else 80
        pinned_netloc = ip_host if port == default_port else f"{ip_host}:{port}"
        pinned_url = urlunsplit((scheme, pinned_netloc, parts.path or "/", parts.query, ""))
        pin = True
    else:
        pinned_url = urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))
        pin = False
    if dns_failed:
        pin = False
    return OutboundTarget(
        url=raw,
        pinned_url=pinned_url,
        host=host,
        host_header=host_header,
        port=port,
        resolved_ip=resolved_ip,
        pin=pin,
        https=scheme == "https",
    )


def validate_provider_base_url(url: str, settings: Settings | None = None) -> str:
    """Validate a provider/custom-model base URL; returns the original URL.

    Unresolved test/private hostnames are permitted only through the explicit
    private-network override or allowlist; a public host that cannot be
    resolved is passed through because the subsequent connection will fail
    closed anyway and test doubles use reserved names such as ``upstream.test``.
    """
    target = validate_outbound_url(
        url,
        settings,
        purpose="provider base URL",
        field_name="provider base URL",
        allow_unresolved=True,
    )
    return target.url


def validate_otlp_endpoint(
    url: str,
    settings: Settings | None = None,
    *,
    allow_unresolved: bool = False,
) -> OutboundTarget:
    return validate_outbound_url(
        url,
        settings,
        purpose="OTLP destination",
        field_name="OTLP endpoint",
        require_https=True,
        allow_unresolved=allow_unresolved,
    )


def validate_oidc_endpoint(
    url: str,
    settings: Settings | None = None,
    *,
    field_name: str = "OIDC endpoint",
) -> OutboundTarget:
    return validate_outbound_url(
        url,
        settings,
        purpose="OIDC endpoint",
        field_name=field_name,
        require_https=True,
    )
