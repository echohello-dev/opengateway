"""Per-dialect authentication header extraction (ADR-004 §3).

Authentication always runs before body parsing. Each dialect reads only
its own credential headers:

- OpenAI paths: ``Authorization: Bearer <key>`` only.
- Anthropic paths: ``x-api-key`` or ``Authorization: Bearer <key>``.
  When both are sent they must carry the same key.
- Gemini paths: ``x-goog-api-key`` only; sending ``Authorization`` as
  well is rejected.
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from opengateway.errors import InvalidApiKeyError, InvalidRequestError

if TYPE_CHECKING:
    from opengateway.mojo_bridge.auth import AuthResult


def _authenticate_token(token: str | None) -> AuthResult:
    # Lazy import avoids a package-initialisation cycle between
    # opengateway.mojo_bridge.__init__ and the dialect modules.
    from opengateway.mojo_bridge.auth import authenticate_token

    return authenticate_token(token)


# 2026-10-21 is what current Anthropic SDKs send. It only narrows what a request
# may contain, so both versions share one request and response shape here.
ANTHROPIC_VERSIONS = ("2023-06-01", "2026-10-21")
ANTHROPIC_VERSION_HEADER = "anthropic-version"
ANTHROPIC_BETA_HEADER = "anthropic-beta"
_BETA_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


def header_value(headers: Mapping[str, str] | None, name: str) -> str | None:
    """Case-insensitive header lookup for FastAPI/Starlette and plain dicts."""
    if not headers:
        return None
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return value if isinstance(value, str) else str(value)
    return None


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    if authorization[:7].lower() != "bearer ":
        return None
    token = authorization[7:].strip()
    return token or None


def authenticate_openai(headers: Mapping[str, str] | None) -> AuthResult:
    """OpenAI Responses auth accepts only ``Authorization: Bearer``."""
    token = _extract_bearer(header_value(headers, "authorization"))
    if token is None:
        raise InvalidApiKeyError("missing or malformed authorization header")
    return _authenticate_token(token)


def authenticate_anthropic(headers: Mapping[str, str] | None) -> AuthResult:
    """Read ``x-api-key`` and/or Bearer auth; both must match when present."""
    x_api_key = (header_value(headers, "x-api-key") or "").strip()
    authorization = header_value(headers, "authorization")
    bearer = _extract_bearer(authorization)
    if authorization is not None and authorization.strip() and bearer is None:
        raise InvalidApiKeyError("authorization header must use Bearer scheme")
    if x_api_key and bearer:
        if not hmac.compare_digest(x_api_key, bearer):
            raise InvalidApiKeyError("x-api-key and Authorization headers do not match")
        return _authenticate_token(x_api_key)
    if x_api_key:
        return _authenticate_token(x_api_key)
    if bearer:
        return _authenticate_token(bearer)
    raise InvalidApiKeyError("missing x-api-key or authorization header")


def authenticate_gemini(headers: Mapping[str, str] | None) -> AuthResult:
    """Gemini accepts only ``x-goog-api-key`` and rejects Authorization."""
    api_key = (header_value(headers, "x-goog-api-key") or "").strip()
    authorization = header_value(headers, "authorization")
    if authorization is not None and authorization.strip():
        raise InvalidApiKeyError("send x-goog-api-key only; Authorization is not allowed")
    if not api_key:
        raise InvalidApiKeyError("missing x-goog-api-key header")
    return _authenticate_token(api_key)


def validate_anthropic_version(headers: Mapping[str, str] | None) -> str:
    """Accept only the ``anthropic-version`` values in ``ANTHROPIC_VERSIONS``."""
    expected = " or ".join(ANTHROPIC_VERSIONS)
    value = header_value(headers, ANTHROPIC_VERSION_HEADER)
    if value is None or not value.strip():
        raise InvalidRequestError(
            f"missing {ANTHROPIC_VERSION_HEADER} header; expected {expected}",
            param=ANTHROPIC_VERSION_HEADER,
        )
    version = value.strip()
    if version not in ANTHROPIC_VERSIONS:
        raise InvalidRequestError(
            f"unsupported {ANTHROPIC_VERSION_HEADER}: {version!r}; expected {expected}",
            param=ANTHROPIC_VERSION_HEADER,
        )
    return version


def parse_anthropic_beta(headers: Mapping[str, str] | None) -> list[str]:
    """Validate and parse a comma-separated ``anthropic-beta`` header."""
    raw = header_value(headers, ANTHROPIC_BETA_HEADER)
    if raw is None or not raw.strip():
        return []
    tokens: list[str] = []
    for piece in raw.split(","):
        token = piece.strip()
        if not token or not _BETA_TOKEN_RE.fullmatch(token):
            raise InvalidRequestError(
                f"invalid {ANTHROPIC_BETA_HEADER} header token: {piece!r}",
                param=ANTHROPIC_BETA_HEADER,
            )
        if token not in tokens:
            tokens.append(token)
    return tokens
