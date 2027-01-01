"""Auth entry point callable from Mojo.

Validates the Authorization header and returns a serialisable auth
result that the Mojo handler can pass back to the Python provider
stack.

Lookup order:

1. Missing or non-bearer header. When ``REQUIRE_AUTH`` is false, return
   an anonymous caller. Otherwise raise ``InvalidApiKeyError``.
2. Root key match (constant-time-ish compare) — always available, no I/O.
   A presented bearer token is checked even when ``REQUIRE_AUTH`` is false.
3. Control-plane inference keys and the virtual key store (Postgres, when
   ``database_url`` is configured), looked up live by key hash so budget
   consumption, revocation and model changes take effect immediately.
4. Anything else raises ``InvalidApiKeyError`` (a ``PermissionError``,
   code ``invalid_api_key``, HTTP 401).
"""

from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass
from typing import Any

from opengateway.config import get_settings
from opengateway.errors import InvalidApiKeyError
from opengateway.key_hashes import (
    constant_time_equals,
    hash_secret,
    secret_hash_candidates,
)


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


# Kept as an empty compatibility surface for tests/tools that clear it.
# Legacy virtual-key auth is intentionally looked up live: caching mutable
# budget counters or revocation status for even a few seconds lets a key
# overspend or continue after revocation.
_cache: dict[str, tuple[AuthResult, float]] = {}


def _anonymous_result() -> AuthResult:
    """Caller accepted because ``REQUIRE_AUTH`` is false.

    No allow-list, budget, cost cap, or rate limit. ``key_id`` is
    ``anonymous`` so usage recording skips it, the same as the root key.
    """
    return AuthResult(
        key_id="anonymous",
        name="anonymous",
        is_admin=False,
        models=None,
        max_budget=None,
        budget_used=0.0,
        tpm_limit=None,
        rpm_limit=None,
    )


def authenticate_token(token: str | None) -> AuthResult:
    """Validate a raw API key token (already extracted from its header)."""
    settings = get_settings()
    if not token or not token.strip():
        raise InvalidApiKeyError("missing or malformed authorization header")
    token = token.strip()

    if constant_time_equals(token, settings.root_key):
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

    cp_key = get_control_plane_service().lookup_inference_token(token)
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

    record = _lookup_virtual_key_candidates(secret_hash_candidates(token, settings))
    if record is None:
        raise InvalidApiKeyError("invalid virtual key")
    return record


def authenticate_authorization(authorization: str | None) -> AuthResult:
    """Validate the Authorization header.

    Returns the root AuthResult when the bearer matches the configured
    root key; otherwise consults the control plane and virtual key store.
    Raises ``InvalidApiKeyError`` for any failure. When ``REQUIRE_AUTH``
    is false, a missing or non-bearer header returns an anonymous caller
    instead of raising; a presented bearer token is still checked.
    """
    token = _extract_bearer(authorization)
    if token is None:
        if not get_settings().require_auth:
            return _anonymous_result()
        raise InvalidApiKeyError("missing or malformed authorization header")
    return authenticate_token(token)


def auth_result_to_dict(auth: AuthResult) -> dict[str, Any]:
    return asdict(auth)


def _lookup_virtual_key(key_hash: str) -> AuthResult | None:
    return _lookup_virtual_key_candidates([key_hash])


def _lookup_virtual_key_candidates(candidates: list[str]) -> AuthResult | None:
    from opengateway.mojo_bridge.db import get_store

    store = get_store()
    if store is None:
        return None
    record = None
    matched_hash: str | None = None
    for candidate in candidates:
        record = store.lookup(candidate)
        if record is not None:
            matched_hash = candidate
            break
    if record is None:
        return None
    if matched_hash is not None and matched_hash != candidates[0]:
        updater = getattr(store, "update_key_hash", None)
        if callable(updater):
            with contextlib.suppress(Exception):
                updater(record.key_id, matched_hash, candidates[0])

    return AuthResult(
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


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    lower = authorization.lower()
    if not lower.startswith("bearer "):
        return None
    return authorization[7:].strip() or None


def _hash_key(key: str) -> str:
    return hash_secret(key, get_settings())
