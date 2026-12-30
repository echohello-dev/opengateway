"""Fail-closed secret masking for CLI output (ADR-011 / issue #144).

The CLI applies masking to every envelope before printing. Field names that
imply credentials are always masked; values that look like keys, tokens,
bearer credentials, private keys or embedded URL query secrets are masked even
under unknown field names. Masking recurses through dicts and lists and falls
back to masking any unknown non-JSON object.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "***"

_SENSITIVE_EXACT = {
    "secret",
    "secrets",
    "token",
    "password",
    "passwd",
    "authorization",
    "apikey",
    "api_key",
    "api-key",
    "privatekey",
    "private_key",
    "private-key",
    "clientsecret",
    "client_secret",
    "client-secret",
    "sessiontoken",
    "session_token",
    "accesstoken",
    "access_token",
    "refreshtoken",
    "refresh_token",
    "devicecode",
    "device_code",
    "value",
    "webhookurl",
    "webhook_url",
    "bottoken",
    "bot_token",
    "secretaccesskey",
    "aws_secret_access_key",
    "aws_session_token",
    "keymaterial",
    "key_material",
    "invite_token",
    "admin_key",
    "root_key",
    "master_key",
    "kek",
}

# Token prefixes used by OpenGateway and common providers. Matching is
# deliberately broad so an unknown field name cannot leak a key.
_SECRET_PREFIX_RE = re.compile(
    r"(?i)(?:"
    r"sk-[a-z0-9_-]{6,}"
    r"|sk_(?:live|test)_[a-z0-9]{8,}"
    r"|sess_[a-z0-9_-]{8,}"
    r"|eyJ[a-z0-9_-]{10,}\.[a-z0-9_-]{10,}\.[a-z0-9_-]{6,}"
    r"|gh[pousr]_[a-z0-9]{10,}"
    r"|github_pat_[a-z0-9_]{10,}"
    r"|xox[baprs]-[a-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|ASIA[0-9A-Z]{12,}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|glpat-[a-z0-9_-]{10,}"
    r"|Bearer\s+[A-Za-z0-9._~+/-]{8,}=*"
    r")"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*", re.S)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|access_token|api_key|key|secret|password|signature|sig)=)([^&#\s]+)"
)
_DSN_PASSWORD_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")


def _normalise_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def is_sensitive_field(key: str) -> bool:
    norm = _normalise_key(key)
    if norm in _SENSITIVE_EXACT:
        return True
    return norm.endswith(
        (
            "_secret",
            "_token",
            "_password",
            "_passwd",
            "_api_key",
            "_apikey",
            "_private_key",
            "_access_key",
            "_secret_key",
            "_webhook_url",
            "_credential",
        )
    )


def looks_like_secret(value: str) -> bool:
    if not value:
        return False
    if _PRIVATE_KEY_RE.search(value):
        return True
    if _SECRET_PREFIX_RE.search(value):
        return True
    if _QUERY_SECRET_RE.search(value):
        return True
    return bool(_DSN_PASSWORD_RE.search(value))


def mask_value_text(value: str) -> str:
    if not value:
        return value
    masked = _PRIVATE_KEY_RE.sub(MASK, value)
    masked = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}{MASK}", masked)
    masked = _DSN_PASSWORD_RE.sub(lambda m: f"{m.group(1)}{MASK}{m.group(3)}", masked)
    masked = _SECRET_PREFIX_RE.sub(MASK, masked)
    return masked


def mask_secret(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and not value:
        return value
    return MASK


def mask_data(
    value: Any,
    *,
    reveal_secret_fields: bool = False,
    _ancestor_sensitive: bool = False,
) -> Any:
    """Return a structurally-copied value with secrets masked.

    ``reveal_secret_fields`` only permits the one-time ``secret`` field on
    dedicated key-create/rotate commands; all other secret fields and
    key-like values still mask.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if _ancestor_sensitive:
            return mask_secret(value)
        return mask_value_text(value)
    if isinstance(value, list):
        return [
            mask_data(
                item,
                reveal_secret_fields=reveal_secret_fields,
                _ancestor_sensitive=_ancestor_sensitive,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            mask_data(
                item,
                reveal_secret_fields=reveal_secret_fields,
                _ancestor_sensitive=_ancestor_sensitive,
            )
            for item in value
        ]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            norm = _normalise_key(key)
            sensitive = _ancestor_sensitive or is_sensitive_field(key)
            if reveal_secret_fields and norm in {"secret", "token"} and not _ancestor_sensitive:
                result[key] = item
                continue
            if sensitive and not isinstance(item, (dict, list, tuple)):
                result[key] = mask_secret(item)
                continue
            result[key] = mask_data(
                item,
                reveal_secret_fields=reveal_secret_fields,
                _ancestor_sensitive=sensitive,
            )
        return result
    # Fail closed for anything not known to be JSON-safe.
    return MASK
