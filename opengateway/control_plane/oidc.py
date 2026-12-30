"""OIDC authorization-code flow helpers for dashboard SSO (ADR-009 / #140).

Uses stdlib RSA PKCS#1 v1.5 verification for RS256/RS384/RS512 JWTs and
``httpx`` for discovery, token exchange and userinfo. No optional crypto or
JWT package is required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from opengateway.control_plane.constants import (
    ORG_ROLES,
    WORKSPACE_ROLE_ALIASES,
    WORKSPACE_ROLES,
)


class OIDCError(Exception):
    """An OIDC provider interaction or token validation failed."""


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "generic": {
        "name": "Generic OpenID Connect",
        "description": "Any standards-compliant OIDC provider using discovery.",
        "groups_claim": "groups",
        "scopes": "openid profile email",
        "issuer_template": None,
    },
    "entra": {
        "name": "Microsoft Entra ID",
        "description": "Entra ID (Azure AD) v2.0 issuer for a tenant.",
        "groups_claim": "groups",
        "scopes": "openid profile email",
        "issuer_template": "https://login.microsoftonline.com/{tenant}/v2.0",
        "notes": (
            "Configure an App registration redirect URI to "
            "/admin/v1/sso/callback, emit the groups claim (or use "
            "userinfo), and grant the optional groups claim for large tenants."
        ),
    },
    "okta": {
        "name": "Okta",
        "description": "Okta org authorization server or custom authorization server.",
        "groups_claim": "groups",
        "scopes": "openid profile email",
        "issuer_template": "https://{domain}/oauth2/default",
        "notes": (
            "Create an OIDC Web Application, add /admin/v1/sso/callback as a "
            "sign-in redirect URI, and add a groups claim named 'groups'."
        ),
    },
}


@dataclass(frozen=True, slots=True)
class OIDCProviderConfig:
    provider_id: str
    preset: str
    display_name: str
    issuer: str
    client_id: str
    client_secret: str | None
    redirect_uri: str
    scopes: tuple[str, ...]
    groups_claim: str
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    jwks_uri: str | None = None
    userinfo_endpoint: str | None = None
    timeout: float = 10.0


@dataclass(frozen=True, slots=True)
class OIDCDiscovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None = None


def _validated_request(
    url: str,
    *,
    field_name: str,
    headers: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, str], dict[str, str] | None]:
    from opengateway.errors import GatewayError
    from opengateway.outbound import validate_oidc_endpoint

    try:
        target = validate_oidc_endpoint(url, field_name=field_name)
    except GatewayError as exc:
        raise OIDCError(str(exc)) from exc
    request_headers = dict(headers or {})
    extensions: dict[str, str] | None = None
    if target.pin:
        request_headers["Host"] = target.host_header
        if target.https:
            extensions = {"sni_hostname": target.host}
        return target.pinned_url, request_headers, extensions
    return target.url, request_headers, extensions


def normalize_issuer(issuer: str) -> str:
    return issuer.strip().rstrip("/")


def configured(config: OIDCProviderConfig) -> bool:
    return bool(config.issuer and config.client_id)


def discover(config: OIDCProviderConfig) -> OIDCDiscovery:
    """Load provider endpoints from explicit config or OIDC discovery."""
    issuer = normalize_issuer(config.issuer)
    if not issuer or not config.client_id:
        raise OIDCError("OIDC provider is not configured")
    _validated_request(issuer, field_name="OIDC issuer")
    if config.authorization_endpoint and config.token_endpoint and config.jwks_uri:
        authz_url = _validated_request(
            config.authorization_endpoint, field_name="OIDC authorization endpoint"
        )[0]
        token_url = _validated_request(config.token_endpoint, field_name="OIDC token endpoint")[0]
        jwks_url = _validated_request(config.jwks_uri, field_name="OIDC JWKS URI")[0]
        userinfo_url = config.userinfo_endpoint
        if userinfo_url:
            userinfo_url = _validated_request(userinfo_url, field_name="OIDC userinfo endpoint")[0]
        return OIDCDiscovery(
            issuer=issuer,
            authorization_endpoint=authz_url,
            token_endpoint=token_url,
            jwks_uri=jwks_url,
            userinfo_endpoint=userinfo_url,
        )
    url = f"{issuer}/.well-known/openid-configuration"
    request_url, request_headers, extensions = _validated_request(
        url, field_name="OIDC discovery URL"
    )
    try:
        with httpx.Client(timeout=config.timeout) as client:
            response = client.get(
                request_url,
                headers=request_headers or None,
                extensions=extensions,
            )
    except httpx.HTTPError as exc:
        raise OIDCError("OIDC discovery request failed") from exc
    if response.status_code >= 400:
        raise OIDCError(f"OIDC discovery failed with HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise OIDCError("OIDC discovery returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise OIDCError("OIDC discovery returned an invalid document")
    authz = payload.get("authorization_endpoint")
    token = payload.get("token_endpoint")
    jwks = payload.get("jwks_uri")
    if not all(isinstance(value, str) and value for value in (authz, token, jwks)):
        raise OIDCError("OIDC discovery is missing required endpoints")
    discovered_issuer = payload.get("issuer")
    if isinstance(discovered_issuer, str) and normalize_issuer(discovered_issuer) != issuer:
        raise OIDCError("OIDC discovery issuer does not match configured issuer")
    authz_url = _validated_request(str(authz), field_name="OIDC authorization endpoint")[0]
    token_url = _validated_request(str(token), field_name="OIDC token endpoint")[0]
    jwks_url = _validated_request(str(jwks), field_name="OIDC JWKS URI")[0]
    userinfo = payload.get("userinfo_endpoint")
    userinfo_raw = config.userinfo_endpoint or (
        str(userinfo) if isinstance(userinfo, str) and userinfo else None
    )
    userinfo_url = (
        _validated_request(userinfo_raw, field_name="OIDC userinfo endpoint")[0]
        if userinfo_raw
        else None
    )
    return OIDCDiscovery(
        issuer=issuer,
        authorization_endpoint=authz_url,
        token_endpoint=token_url,
        jwks_uri=jwks_url,
        userinfo_endpoint=userinfo_url,
    )


def build_authorization_url(
    *,
    discovery: OIDCDiscovery,
    config: OIDCProviderConfig,
    state: str,
    nonce: str,
    code_challenge: str,
) -> str:
    params = {
        "response_type": "code",
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "scope": " ".join(config.scopes),
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    separator = "&" if "?" in discovery.authorization_endpoint else "?"
    return f"{discovery.authorization_endpoint}{separator}{urlencode(params)}"


def exchange_code(
    *,
    discovery: OIDCDiscovery,
    config: OIDCProviderConfig,
    code: str,
    code_verifier: str,
) -> dict[str, Any]:
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config.redirect_uri,
        "client_id": config.client_id,
        "code_verifier": code_verifier,
    }
    if config.client_secret:
        form["client_secret"] = config.client_secret
    token_url, token_headers, token_extensions = _validated_request(
        discovery.token_endpoint,
        field_name="OIDC token endpoint",
        headers={"Accept": "application/json"},
    )
    try:
        with httpx.Client(timeout=config.timeout) as client:
            response = client.post(
                token_url,
                data=form,
                headers=token_headers,
                extensions=token_extensions,
            )
    except httpx.HTTPError as exc:
        raise OIDCError("OIDC token exchange request failed") from exc
    if response.status_code >= 400:
        raise OIDCError(f"OIDC token exchange failed with HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise OIDCError("OIDC token endpoint returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise OIDCError("OIDC token endpoint returned an invalid document")
    if not isinstance(payload.get("id_token"), str) or not payload["id_token"]:
        raise OIDCError("OIDC token response did not include an id_token")
    return payload


def fetch_userinfo(
    *,
    discovery: OIDCDiscovery,
    config: OIDCProviderConfig,
    access_token: str,
) -> dict[str, Any] | None:
    if not discovery.userinfo_endpoint:
        return None
    userinfo_url, userinfo_headers, userinfo_extensions = _validated_request(
        discovery.userinfo_endpoint,
        field_name="OIDC userinfo endpoint",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    try:
        with httpx.Client(timeout=config.timeout) as client:
            response = client.get(
                userinfo_url,
                headers=userinfo_headers,
                extensions=userinfo_extensions,
            )
    except httpx.HTTPError as exc:
        raise OIDCError("OIDC userinfo request failed") from exc
    if response.status_code >= 400:
        raise OIDCError(f"OIDC userinfo failed with HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise OIDCError("OIDC userinfo returned invalid JSON") from exc
    return payload if isinstance(payload, dict) else None


def fetch_jwks(*, discovery: OIDCDiscovery, config: OIDCProviderConfig) -> list[dict[str, Any]]:
    jwks_url, jwks_headers, jwks_extensions = _validated_request(
        discovery.jwks_uri, field_name="OIDC JWKS URI"
    )
    try:
        with httpx.Client(timeout=config.timeout) as client:
            response = client.get(
                jwks_url,
                headers=jwks_headers or None,
                extensions=jwks_extensions,
            )
    except httpx.HTTPError as exc:
        raise OIDCError("OIDC JWKS request failed") from exc
    if response.status_code >= 400:
        raise OIDCError(f"OIDC JWKS request failed with HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise OIDCError("OIDC JWKS returned invalid JSON") from exc
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if not isinstance(keys, list):
        raise OIDCError("OIDC JWKS did not contain keys")
    return [key for key in keys if isinstance(key, dict)]


# ── JWT verification (stdlib RSA PKCS#1 v1.5) ──────────────────────────────

_DIGEST_INFO = {
    "RS256": ("sha256", bytes.fromhex("3031300d060960864801650304020105000420")),
    "RS384": ("sha384", bytes.fromhex("3041300d060960864801650304020205000430")),
    "RS512": ("sha512", bytes.fromhex("3051300d060960864801650304020305000440")),
}


def _b64url_decode(segment: str) -> bytes:
    try:
        padded = segment + "=" * (-len(segment) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise OIDCError("malformed base64url segment") from exc


def _b64url_int(value: str) -> int:
    return int.from_bytes(_b64url_decode(value), "big")


def _verify_rsa_signature(
    *,
    alg: str,
    signing_input: bytes,
    signature: bytes,
    modulus: int,
    exponent: int,
) -> bool:
    meta = _DIGEST_INFO.get(alg)
    if meta is None:
        raise OIDCError(f"unsupported JWT algorithm: {alg}")
    digest_name, prefix = meta
    digest = hashlib.new(digest_name, signing_input).digest()
    expected = prefix + digest
    key_size = (modulus.bit_length() + 7) // 8
    if len(signature) != key_size:
        return False
    signatures_int = int.from_bytes(signature, "big")
    message_int = pow(signatures_int, exponent, modulus)
    try:
        encoded = message_int.to_bytes(key_size, "big")
    except OverflowError:
        return False
    padding_len = key_size - len(expected) - 3
    if padding_len < 8:
        return False
    expected_encoded = b"\x00\x01" + (b"\xff" * padding_len) + b"\x00" + expected
    return hmac.compare_digest(encoded, expected_encoded)


def verify_id_token(
    *,
    token: str,
    jwks: list[dict[str, Any]],
    issuer: str,
    client_id: str,
    nonce: str | None = None,
    now: float | None = None,
    leeway: float = 60.0,
) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise OIDCError("id_token is not a JWT")
    header_b64, payload_b64, signature_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OIDCError("id_token contains invalid JSON") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OIDCError("id_token header or payload is not an object")
    alg = str(header.get("alg") or "")
    if alg not in _DIGEST_INFO:
        raise OIDCError(f"unsupported id_token algorithm: {alg or 'none'}")
    kid = header.get("kid")
    candidates = [
        key
        for key in jwks
        if key.get("kty") == "RSA"
        and key.get("n")
        and key.get("e")
        and (kid is None or key.get("kid") in (None, kid))
        and key.get("alg") in (None, alg)
        and key.get("use") in (None, "sig")
    ]
    if not candidates:
        raise OIDCError("no matching signing key in OIDC JWKS")
    signature = _b64url_decode(signature_b64)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    verified = False
    for key in candidates:
        try:
            modulus = _b64url_int(str(key["n"]))
            exponent = _b64url_int(str(key["e"]))
        except (ValueError, OIDCError):
            continue
        if _verify_rsa_signature(
            alg=alg,
            signing_input=signing_input,
            signature=signature,
            modulus=modulus,
            exponent=exponent,
        ):
            verified = True
            break
    if not verified:
        raise OIDCError("id_token signature verification failed")

    now = time.time() if now is None else now
    token_issuer = normalize_issuer(str(claims.get("iss") or ""))
    if token_issuer != normalize_issuer(issuer):
        raise OIDCError("id_token issuer does not match")
    audience = claims.get("aud")
    if isinstance(audience, str):
        aud_values = [audience]
    elif isinstance(audience, list):
        aud_values = [str(item) for item in audience]
    else:
        aud_values = []
    if client_id not in aud_values:
        raise OIDCError("id_token audience does not match client_id")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) + leeway <= now:
        raise OIDCError("id_token is expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and float(nbf) > now + leeway:
        raise OIDCError("id_token is not valid yet")
    if nonce is not None and not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise OIDCError("id_token nonce does not match")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise OIDCError("id_token is missing subject")
    return claims


# ── Group mapping validation ────────────────────────────────────────────────


def normalize_workspace_role_for_mapping(role: str) -> str:
    cleaned = role.strip()
    if cleaned in WORKSPACE_ROLES:
        return cleaned
    alias = WORKSPACE_ROLE_ALIASES.get(cleaned)
    if alias is not None:
        return alias
    raise ValueError(f"workspace role must be one of {', '.join(WORKSPACE_ROLES)}")


def normalize_group_role_map(raw: Any) -> dict[str, dict[str, str]]:
    """Validate and normalise group -> role mapping.

    Accepted values:
    - an org role string, e.g. ``"viewer"`` (or an object
      ``{"org_role": "viewer"}``)
    - ``{"workspace_id": "ws_...", "workspace_role": "developer"}``
    - both an org role and a workspace role in one object.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("group role map must be an object")
    normalized: dict[str, dict[str, str]] = {}
    for group, value in raw.items():
        if not isinstance(group, str) or not group.strip():
            raise ValueError("group role map keys must be non-empty strings")
        group_name = group.strip()
        entry: dict[str, str] = {}
        if isinstance(value, str):
            role = value.strip()
            if role in ORG_ROLES:
                entry["org_role"] = role
            else:
                raise ValueError(
                    f"group {group_name}: role string must be an org role; "
                    "use an object with workspace_id and workspace_role for workspace roles"
                )
        elif isinstance(value, dict):
            if "org_role" in value and value["org_role"] is not None:
                org_role = str(value["org_role"]).strip()
                if org_role not in ORG_ROLES:
                    raise ValueError(f"group {group_name}: invalid org_role {org_role!r}")
                entry["org_role"] = org_role
            workspace_id = value.get("workspace_id")
            workspace_role = value.get("workspace_role")
            if "role" in value and value["role"] is not None and "org_role" not in entry:
                role = str(value["role"]).strip()
                if role in ORG_ROLES and not workspace_id:
                    entry["org_role"] = role
                elif workspace_id:
                    workspace_role = workspace_role or role
                else:
                    raise ValueError(
                        f"group {group_name}: role {role!r} requires workspace_id for workspace roles"
                    )
            if workspace_role is not None:
                if not isinstance(workspace_id, str) or not workspace_id.strip():
                    raise ValueError(f"group {group_name}: workspace_role requires workspace_id")
                try:
                    entry["workspace_role"] = normalize_workspace_role_for_mapping(
                        str(workspace_role)
                    )
                except ValueError as exc:
                    raise ValueError(f"group {group_name}: {exc}") from exc
                entry["workspace_id"] = workspace_id.strip()
            elif workspace_id is not None and "workspace_role" not in entry:
                raise ValueError(f"group {group_name}: workspace_id requires workspace_role")
        else:
            raise ValueError(f"group {group_name}: mapping must be a string or object")
        if not entry:
            raise ValueError(f"group {group_name}: mapping must grant at least one role")
        normalized[group_name] = dict(sorted(entry.items()))
    return dict(sorted(normalized.items()))
