from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Any

import redis.asyncio as redis
import structlog
from fastapi import HTTPException, Request

from opengateway.mojo_bridge.auth import AuthResult, authenticate_authorization
from opengateway.request_log import log_chat_outcome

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
        team_id=None,
        org_id=None,
        name=result.name,
        is_admin=result.is_admin,
        models=models,
        max_budget=result.max_budget,
        budget_used=result.budget_used,
        max_cost_usd=result.max_cost_usd,
        tpm_limit=result.tpm_limit,
        rpm_limit=result.rpm_limit,
        metadata={},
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
        """Hash a key for storage and lookup comparison."""
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def _extract_bearer(self, request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return None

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
            try:
                result = authenticate_authorization(request.headers.get("authorization"))
            except PermissionError as exc:
                _log_auth_failure(started)
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            return _virtual_key_from_result(result, key_hash="anonymous")

        key_hash = self._hash_key(token)
        # Root key stays a local compare so the key this service was
        # constructed with is the one FastAPI accepts, with no store I/O.
        if key_hash == self._hash_key(self.root_key):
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

        try:
            result = await asyncio.to_thread(
                authenticate_authorization, request.headers.get("authorization")
            )
        except PermissionError as exc:
            _log_auth_failure(started)
            raise HTTPException(status_code=401, detail="invalid virtual key") from exc

        return _virtual_key_from_result(result, key_hash=key_hash)
