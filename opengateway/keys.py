from __future__ import annotations

import secrets
import string

# Legacy alphanumeric tokens (ADR-001 v1) and URL-safe base64 tokens (v2)
# both remain valid inputs; new keys are generated with URL-safe base64 so
# 32 random bytes encode to 43 characters (256 bits of entropy).
ALPHABET = string.ascii_letters + string.digits
URLSAFE_ALPHABET = ALPHABET + "-_"
TOKEN_ALPHABET = URLSAFE_ALPHABET
DEFAULT_PREFIX = "sk-og"


def generate_key(prefix: str = DEFAULT_PREFIX, entropy_bytes: int = 32) -> str:
    """Generate a URL-safe API key.

    Format: ``{prefix}-{token}`` where the token is unpadded URL-safe base64
    of ``entropy_bytes`` cryptographically random bytes. The default 32 bytes
    encode to 43 characters and carry 256 bits of entropy.
    """
    token = secrets.token_urlsafe(entropy_bytes)
    return f"{prefix}-{token}"


def generate_test_key() -> str:
    """Generate a key for testing (shorter, clearly marked)."""
    return generate_key(prefix="sk-og-test", entropy_bytes=16)


def is_valid_key_format(key: str, prefix: str = DEFAULT_PREFIX) -> bool:
    """Validate key format without checking the database.

    Accepts both new URL-safe base64 tokens and legacy 32-character
    alphanumeric tokens so existing keys keep working during migration.
    """
    if not key.startswith(f"{prefix}-"):
        return False
    token = key[len(prefix) + 1 :]
    if len(token) < 16:
        return False
    return all(c in TOKEN_ALPHABET for c in token)
