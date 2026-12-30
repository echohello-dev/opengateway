"""Workload identity principal validation and token exchange.

A workload identity principal is configured for exactly one provider
(OpenAI, Anthropic, Bedrock or Vertex). Its token file is exchanged for a
short-lived provider credential at request time; a configured principal
always takes precedence over stored and environment provider keys and the
gateway never falls back to those keys when the exchange fails.

Exchange adapters:
- ``openai`` / ``anthropic``: OAuth 2.0 token exchange (RFC 8693) form POST
  to ``exchange_url`` (provider default or configured override), returning
  a short-lived access token.
- ``bedrock``: AWS STS ``AssumeRoleWithWebIdentity`` XML API in the
  configured region, returning temporary access key / secret / session token.
- ``vertex``: Google STS token exchange form POST at
  ``https://sts.googleapis.com/v1/token`` returning a short-lived access token.

Exchange responses are cached until shortly before expiry. Failures are not
cached and never fall back to a stored key.
"""

from __future__ import annotations

import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from opengateway.credentials.models import WorkloadIdentityPrincipal

_DEFAULT_EXCHANGE_URLS = {
    "openai": "https://auth.openai.com/oauth/token",
    "anthropic": "https://api.anthropic.com/v1/oauth/token",
    "vertex": "https://sts.googleapis.com/v1/token",
}

_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
_JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"


class WorkloadIdentityExchangeError(Exception):
    """A workload identity token could not be read or exchanged."""


@dataclass(frozen=True, slots=True)
class WorkloadCredential:
    """Short-lived provider credential produced by a principal exchange."""

    provider: str
    access_token: str = ""
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    expires_at: float | None = None

    def as_provider_key(self) -> str:
        """Opaque provider key passed to the provider adapter."""
        if self.provider == "bedrock":
            parts = [
                self.access_key_id or "",
                self.secret_access_key or "",
                self.session_token or "",
            ]
            return ":".join(parts)
        return self.access_token

    def __repr__(self) -> str:  # pragma: no cover - safety guard
        return f"WorkloadCredential(provider={self.provider!r}, credentials=<redacted>)"


_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, WorkloadCredential]] = {}


def _cache_key(principal: WorkloadIdentityPrincipal) -> str:
    return f"{principal.id or principal.provider}:{principal.token_file}:{principal.provider}"


def reset_workload_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _read_token(principal: WorkloadIdentityPrincipal) -> str:
    try:
        token = Path(principal.token_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise WorkloadIdentityExchangeError(
            f"workload identity token file is not readable for {principal.id}"
        ) from exc
    if not token:
        raise WorkloadIdentityExchangeError(
            f"workload identity token file is empty for {principal.id}"
        )
    return token


def _post_form(url: str, data: dict[str, str]) -> httpx.Response:
    try:
        return httpx.post(
            url,
            data=data,
            headers={"Accept": "application/json, text/xml"},
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        raise WorkloadIdentityExchangeError("token exchange request failed") from exc


def _parse_expiry(expires_in: Any, now: float) -> float | None:
    try:
        seconds = float(expires_in)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return now + seconds


def _exchange_oauth(principal: WorkloadIdentityPrincipal, token: str) -> WorkloadCredential:
    url = principal.exchange_url or _DEFAULT_EXCHANGE_URLS.get(principal.provider, "")
    if not url:
        raise WorkloadIdentityExchangeError(
            f"no token exchange URL configured for {principal.provider}"
        )
    form: dict[str, str] = {
        "grant_type": _TOKEN_EXCHANGE_GRANT,
        "subject_token": token,
        "subject_token_type": principal.subject_token_type or _JWT_TOKEN_TYPE,
    }
    if principal.audience:
        form["audience"] = principal.audience
    if principal.provider == "vertex":
        form["scope"] = "https://www.googleapis.com/auth/cloud-platform"
        if principal.project:
            form.setdefault("audience", principal.project)
    response = _post_form(url, form)
    if response.status_code >= 400:
        raise WorkloadIdentityExchangeError(
            f"token exchange for {principal.provider} failed with HTTP {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise WorkloadIdentityExchangeError(
            f"token exchange for {principal.provider} returned invalid JSON"
        ) from exc
    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise WorkloadIdentityExchangeError(
            f"token exchange for {principal.provider} returned no access_token"
        )
    return WorkloadCredential(
        provider=principal.provider,
        access_token=access_token,
        expires_at=_parse_expiry(payload.get("expires_in"), time.time()),
    )


def _xml_text(element: ET.Element, name: str) -> str | None:
    for child in element.iter():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == name and child.text:
            return child.text.strip()
    return None


def _exchange_bedrock(principal: WorkloadIdentityPrincipal, token: str) -> WorkloadCredential:
    region = principal.region or "us-east-1"
    url = principal.exchange_url or f"https://sts.{region}.amazonaws.com/"
    form = {
        "Action": "AssumeRoleWithWebIdentity",
        "Version": "2011-06-15",
        "RoleArn": principal.role_arn or "",
        "RoleSessionName": principal.session_name,
        "WebIdentityToken": token,
    }
    response = _post_form(url, form)
    if response.status_code >= 400:
        raise WorkloadIdentityExchangeError(
            f"bedrock workload identity exchange failed with HTTP {response.status_code}"
        )
    try:
        root = ET.fromstring(response.text)
    except ET.ParseError as exc:
        raise WorkloadIdentityExchangeError(
            "bedrock workload identity exchange returned invalid XML"
        ) from exc
    access_key_id = _xml_text(root, "AccessKeyId")
    secret_access_key = _xml_text(root, "SecretAccessKey")
    session_token = _xml_text(root, "SessionToken")
    if not (access_key_id and secret_access_key and session_token):
        message = _xml_text(root, "Message") or "missing temporary credentials"
        raise WorkloadIdentityExchangeError(f"bedrock workload identity exchange failed: {message}")
    expiration = _xml_text(root, "Expiration")
    expires_at: float | None = None
    if expiration:
        try:
            from datetime import datetime

            expires_at = datetime.fromisoformat(expiration.replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires_at = None
    return WorkloadCredential(
        provider="bedrock",
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        expires_at=expires_at,
    )


def exchange_workload_identity(
    principal: WorkloadIdentityPrincipal,
    *,
    use_cache: bool = True,
) -> WorkloadCredential:
    """Read ``principal``'s token file and exchange it for a provider credential."""
    key = _cache_key(principal)
    now = time.time()
    if use_cache:
        with _cache_lock:
            cached = _cache.get(key)
            if cached is not None:
                expires_at, credential = cached
                if now < expires_at:
                    return credential
    token = _read_token(principal)
    if principal.provider == "bedrock":
        credential = _exchange_bedrock(principal, token)
    else:
        credential = _exchange_oauth(principal, token)
    if use_cache:
        ttl = 0.0
        if credential.expires_at is not None:
            ttl = credential.expires_at - now
        if ttl > 60 and credential.expires_at is not None:
            with _cache_lock:
                # Refresh slightly before the provider expiry.
                _cache[key] = (credential.expires_at - 60.0, credential)
    return credential
