"""Peppered, versioned hashing for API keys and other bearer secrets.

New hashes use ``HMAC-SHA256`` keyed by the server-side verifier root
(``VERIFIER_ROOT``, falling back to ``ROOT_KEY`` when unset) and carry a
self-describing, versioned prefix::

    hmac-sha256:v1:<key_id>:<64-hex-digest>

``key_id`` is a short public fingerprint of the pepper so multiple peppers can
coexist during rotation without storing the pepper itself. Legacy records
were hashed as the first 32 hex characters of plain SHA-256; those values are
accepted during the configured backward-verification window and upgraded on
the next successful authentication (the raw secret is only available then).
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Any

HASH_SCHEME = "hmac-sha256"
HASH_VERSION = "v1"
HASH_PREFIX = f"{HASH_SCHEME}:{HASH_VERSION}:"
LEGACY_HASH_LENGTH = 32


def _settings(settings: Any | None) -> Any:
    if settings is not None:
        return settings
    from opengateway.config import get_settings

    return get_settings()


def _configured(settings: Any, name: str) -> str | None:
    value = getattr(settings, name, None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def verifier_pepper(settings: Any | None = None) -> bytes:
    """Return the server-side pepper bytes used for new hashes."""
    resolved = _settings(settings)
    configured = _configured(resolved, "verifier_root")
    if configured is not None:
        return configured.encode("utf-8")
    # Compatibility fallback for deployments that have not set VERIFIER_ROOT
    # yet. ROOT_KEY is still a server-side secret, though a dedicated
    # VERIFIER_ROOT is strongly recommended so root-key rotation does not
    # invalidate existing key hashes.
    root_key = _configured(resolved, "root_key") or ""
    return root_key.encode("utf-8")


def previous_verifier_peppers(settings: Any | None = None) -> list[bytes]:
    resolved = _settings(settings)
    raw = _configured(resolved, "verifier_root_previous")
    if raw is None:
        return []
    peppers: list[bytes] = []
    for part in raw.replace("\n", ",").split(","):
        cleaned = part.strip()
        if cleaned:
            peppers.append(cleaned.encode("utf-8"))
    return peppers


def fingerprint_key(settings: Any | None = None) -> bytes:
    resolved = _settings(settings)
    configured = _configured(resolved, "fingerprint_key")
    if configured is not None:
        return configured.encode("utf-8")
    return verifier_pepper(resolved)


def key_id_for_pepper(pepper: bytes) -> str:
    return hashlib.sha256(b"opengateway-verifier-key-id-v1\x00" + pepper).hexdigest()[:16]


def hash_secret_with_pepper(secret: str, pepper: bytes) -> str:
    key_id = key_id_for_pepper(pepper)
    digest = hmac.new(pepper, secret.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{HASH_PREFIX}{key_id}:{digest}"


def hash_secret(secret: str, settings: Any | None = None) -> str:
    """Hash a secret with the configured server-side pepper (HMAC-SHA256)."""
    return hash_secret_with_pepper(secret, verifier_pepper(settings))


def legacy_hash_secret(secret: str) -> str:
    """Legacy truncated plain SHA-256 hash (verification only, never stored new)."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:LEGACY_HASH_LENGTH]


def is_legacy_hash(value: str) -> bool:
    if not isinstance(value, str) or len(value) != LEGACY_HASH_LENGTH:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def is_hmac_hash(value: str) -> bool:
    if not isinstance(value, str) or not value.startswith(HASH_PREFIX):
        return False
    parts = value.split(":")
    return len(parts) == 4 and len(parts[2]) == 16 and len(parts[3]) == 64


def legacy_hash_allowed(settings: Any | None = None, *, now: datetime | None = None) -> bool:
    """Whether legacy SHA-256 hashes are still accepted."""
    resolved = _settings(settings)
    deadline = _configured(resolved, "key_hash_legacy_until")
    if deadline is None:
        return True
    raw = deadline[:-1] + "+00:00" if deadline.endswith("Z") else deadline
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        # Fail closed on a malformed deadline rather than silently accepting
        # legacy hashes forever.
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) <= parsed.astimezone(UTC)


def secret_hash_candidates(
    secret: str,
    settings: Any | None = None,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Ordered lookup hashes: current pepper, previous peppers, legacy hash."""
    resolved = _settings(settings)
    candidates: list[str] = [hash_secret(secret, resolved)]
    for pepper in previous_verifier_peppers(resolved):
        candidate = hash_secret_with_pepper(secret, pepper)
        if candidate not in candidates:
            candidates.append(candidate)
    if legacy_hash_allowed(resolved, now=now):
        legacy = legacy_hash_secret(secret)
        if legacy not in candidates:
            candidates.append(legacy)
    return candidates


def fingerprint_secret(secret: str, settings: Any | None = None) -> str:
    """Non-secret HMAC fingerprint of a key/token (never includes secret parts)."""
    resolved = _settings(settings)
    key = fingerprint_key(resolved)
    digest = hmac.new(
        key,
        b"opengateway-secret-fingerprint-v1\x00" + secret.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]
    return f"fp_{digest}"


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
