from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import redis.asyncio as redis
import structlog
from fastapi import Request

from opengateway.config import get_settings
from opengateway.errors import InvalidApiKeyError
from opengateway.key_hashes import constant_time_equals, hash_secret
from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization
from opengateway.request_log import log_chat_outcome
from opengateway.traces import mask_key

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class VirtualKey:
    """Represents an authenticated virtual key with its permissions."""

    key_hash: str
    key_id: str
    team_id: str | None
    org_id: str | None
    name: str | None
    is_admin: bool
    models: list[str] | None
    max_budget: float | None
    budget_used: float
    max_cost_usd: float | None
    tpm_limit: int | None
    rpm_limit: int | None
    metadata: dict[str, Any]
    workspace_id: str | None = None
    user_id: str | None = None
    groups: list[str] | None = None
    role: str | None = None

    def has_model_access(self, model: str) -> bool:
        if self.models is None:
            return True
        return model in self.models

    def is_within_budget(self) -> bool:
        if self.max_budget is None:
            return True
        return self.budget_used < self.max_budget


def _log_auth_failure(started: float) -> None:
    """Log a FastAPI 401. The body has not been read, so the model is unknown."""
    log_chat_outcome(
        key_id="",
        model="",
        status=401,
        started=started,
        stream=False,
    )


def _virtual_key_from_result(result: AuthResult, *, key_hash: str) -> VirtualKey:
    """Copy a bridge auth result onto the FastAPI virtual key."""
    models = list(result.models) if result.models is not None else None
    return VirtualKey(
        key_hash=key_hash,
        key_id=result.key_id,
        team_id=result.team_id,
        org_id=result.org_id,
        name=result.name,
        is_admin=result.is_admin,
        models=models,
        max_budget=result.max_budget,
        budget_used=result.budget_used,
        max_cost_usd=result.max_cost_usd,
        tpm_limit=result.tpm_limit,
        rpm_limit=result.rpm_limit,
        metadata={},
        workspace_id=result.workspace_id,
        user_id=result.user_id,
        groups=list(result.groups) if result.groups is not None else None,
        role=result.role,
    )


class AuthService:
    """Authenticate requests against the root key or the shared virtual key store.

    Lookup matches the Mojo bridge: hash the bearer token, accept the
    configured root key, otherwise ``VirtualKeyStore.lookup``. Repeat
    lookups are deduped by the bridge's in-process cache.
    """

    def __init__(self, root_key: str, redis_client: redis.Redis | None = None) -> None:
        self.root_key = root_key
        self._redis = redis_client

    @staticmethod
    def _hash_key(key: str) -> str:
        """Hash a key with the versioned peppered HMAC for storage/lookup."""
        return hash_secret(key)

    def _extract_bearer(self, request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return None

    @staticmethod
    def _path(request: Request) -> str:
        try:
            return request.url.path
        except Exception:  # pragma: no cover - defensive
            return ""

    @staticmethod
    def _is_control_plane(path: str) -> bool:
        return path.startswith("/admin/") or path.startswith("/observability/")

    def _records_auth_success(self, request: Request) -> bool:
        path = self._path(request)
        if not self._is_control_plane(path):
            return False
        # Reading the audit log itself must not add a new audit entry, so
        # listing after a mutation shows that mutation newest first.
        return not path.startswith(("/admin/v1/audit", "/observability/audit"))

    def _audit_auth(
        self,
        *,
        actor: str,
        action: str,
        request: Request,
        outcome: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        from opengateway.audit import record_audit_event

        path = self._path(request)
        record_id = getattr(getattr(request, "state", None), "request_id", None)
        record_audit_event(
            actor,
            action,
            path or "/",
            outcome=outcome,
            details=details,
            request_id=str(record_id) if record_id else None,
        )

    def _log_chat_auth_failure(self, request: Request, started: float) -> None:
        if self._path(request) == "/v1/chat/completions":
            _log_auth_failure(started)

    async def authenticate(self, request: Request) -> VirtualKey:
        """Authenticate a request and return the virtual key details.

        The root key is compared locally. Every other bearer token is
        resolved by the bridge, which hashes it and consults the shared
        virtual key store, so the dev server accepts the same keys as
        the Mojo server.
        """
        started = time.perf_counter()
        token = self._extract_bearer(request)
        if not token:
            # Shared with the Mojo bridge, including REQUIRE_AUTH=false.
            if not get_settings().require_auth:
                anonymous = authenticate_authorization(request.headers.get("authorization"))
                return _virtual_key_from_result(anonymous, key_hash="anonymous")
            self._audit_auth(
                actor="anonymous",
                action="auth.failure",
                request=request,
                outcome="denied",
                details={"error_code": "invalid_api_key", "reason": "missing_token"},
            )
            self._log_chat_auth_failure(request, started)
            raise InvalidApiKeyError("missing or malformed authorization header")

        key_hash = self._hash_key(token)
        # Root key stays a local constant-time compare so the key this service
        # was constructed with is the one FastAPI accepts, with no store I/O.
        if constant_time_equals(token, self.root_key):
            if self._records_auth_success(request):
                self._audit_auth(
                    actor="root",
                    action="auth.success",
                    request=request,
                    outcome="allowed",
                )
            return VirtualKey(
                key_hash=key_hash,
                key_id="root",
                team_id=None,
                org_id=None,
                name="root",
                is_admin=True,
                models=None,
                max_budget=None,
                budget_used=0.0,
                max_cost_usd=None,
                tpm_limit=None,
                rpm_limit=None,
                metadata={},
            )

        # Raises InvalidApiKeyError (401 invalid_api_key) on failure.
        try:
            result = authenticate_authorization(request.headers.get("authorization"))
        except Exception as exc:
            code = getattr(exc, "code", "invalid_api_key")
            self._audit_auth(
                actor=mask_key(token) or "unknown",
                action="auth.failure",
                request=request,
                outcome="denied",
                details={
                    "error_code": str(code),
                    "reason": type(exc).__name__,
                },
            )
            self._log_chat_auth_failure(request, started)
            raise

        if self._records_auth_success(request):
            self._audit_auth(
                actor=result.key_id,
                action="auth.success",
                request=request,
                outcome="allowed",
            )
        return _virtual_key_from_result(result, key_hash=key_hash)
