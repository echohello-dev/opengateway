"""Auth entry point callable from Mojo.

Validates the Authorization header and returns a serialisable auth
result that the Mojo handler can pass back to the Python provider
stack.

Lookup order:

1. Root key match (constant-time-ish hash compare) — always available,
   no I/O.
2. Virtual key store (Postgres, when ``database_url`` is configured) —
   looked up by key hash, cached in-process for ``_CACHE_TTL_S``.
3. Anything else raises ``InvalidApiKeyError`` (a ``PermissionError``,
   code ``invalid_api_key``, HTTP 401).
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import asdict, dataclass
from typing import Any

from opengateway.config import get_settings
from opengateway.errors import InvalidApiKeyError

_CACHE_TTL_S = 60.0


@dataclass(frozen=True, slots=True)
class AuthResult:
    key_id: str
    name: str
    is_admin: bool
    models: list[str] | None
    max_budget: float | None
    budget_used: float
    tpm_limit: int | None
    rpm_limit: int | None
    # Dollar cost cap (USD). Independent from ``max_budget`` which is
    # token-denominated (ADR-003 §166). When set, the bridge estimates
    # the upstream cost of each request and rejects before the call when
    # the estimate would exceed this cap. ``None`` = no dollar cap.
    max_cost_usd: float | None = None
    team_id: str | None = None
    org_id: str | None = None
    workspace_id: str | None = None
    user_id: str | None = None
    groups: list[str] | None = None
    role: str | None = None


# key_hash -> (AuthResult, expires_at). In-process only; revocation
# may take up to _CACHE_TTL_S to propagate. Bounded by distinct-key
# cardinality, which is operator-controlled.
_cache: dict[str, tuple[AuthResult, float]] = {}


def authenticate_token(token: str | None) -> AuthResult:
    """Validate a raw API key token (already extracted from its header)."""
    settings = get_settings()
    if not token or not token.strip():
        raise InvalidApiKeyError("missing or malformed authorization header")
    token = token.strip()
    key_hash = _hash_key(token)

    if key_hash == _hash_key(settings.root_key):
        return AuthResult(
            key_id="root",
            name="root",
            is_admin=True,
            models=None,
            max_budget=None,
            budget_used=0.0,
            tpm_limit=None,
            rpm_limit=None,
        )

    # Control-plane keys (ADR-009) are checked live so revocation,
    # expiry, workspace pause and personal-key role loss take effect at
    # request time. They are deliberately not cached here.
    from opengateway.control_plane.service import get_control_plane_service

    cp_key = get_control_plane_service().lookup_inference_key(key_hash)
    if cp_key is not None:
        return AuthResult(
            key_id=str(cp_key["key_id"]),
            name=str(cp_key.get("name") or ""),
            is_admin=False,
            models=cp_key.get("models"),
            max_budget=cp_key.get("max_budget"),
            budget_used=float(cp_key.get("budget_used") or 0.0),
            max_cost_usd=cp_key.get("max_cost_usd"),
            tpm_limit=cp_key.get("tpm_limit"),
            rpm_limit=cp_key.get("rpm_limit"),
            workspace_id=cp_key.get("workspace_id"),
            org_id=cp_key.get("org_id"),
            user_id=cp_key.get("user_id"),
            groups=cp_key.get("groups"),
            role=cp_key.get("role"),
        )

    record = _lookup_virtual_key(key_hash)
    if record is None:
        raise InvalidApiKeyError("invalid virtual key")
    return record


def authenticate_authorization(authorization: str | None) -> AuthResult:
    """Validate the Authorization header.

    Returns the root AuthResult when the bearer matches the configured
    root key; otherwise consults the virtual key store (when
    configured). Raises ``InvalidApiKeyError`` for any failure.
    """
    token = _extract_bearer(authorization)
    if token is None:
        raise InvalidApiKeyError("missing or malformed authorization header")
    return authenticate_token(token)


def auth_result_to_dict(auth: AuthResult) -> dict[str, Any]:
    return asdict(auth)


def _lookup_virtual_key(key_hash: str) -> AuthResult | None:
    cached = _cache.get(key_hash)
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]

    from opengateway.mojo_bridge.db import get_store

    store = get_store()
    if store is None:
        return None
    record = store.lookup(key_hash)
    if record is None:
        return None

    result = AuthResult(
        key_id=record.key_id,
        name=record.name,
        is_admin=record.is_admin,
        models=record.models,
        max_budget=record.max_budget,
        budget_used=record.budget_used,
        max_cost_usd=record.max_cost_usd,
        tpm_limit=record.tpm_limit,
        rpm_limit=record.rpm_limit,
        team_id=getattr(record, "team_id", None),
        org_id=getattr(record, "org_id", None),
        workspace_id=getattr(record, "workspace_id", None),
        user_id=getattr(record, "user_id", None),
        groups=getattr(record, "groups", None),
        role=getattr(record, "role", None),
    )
    _cache[key_hash] = (result, time.monotonic() + _CACHE_TTL_S)
    return result


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    lower = authorization.lower()
    if not lower.startswith("bearer "):
        return None
    return authorization[7:].strip() or None


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]
