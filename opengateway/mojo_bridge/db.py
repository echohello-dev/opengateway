"""Virtual key persistence for the Mojo bridge.

The Mojo layer never talks to Postgres directly; auth goes through
``authenticate_authorization`` in ``opengateway.mojo_bridge.auth``,
which consults a ``VirtualKeyStore`` after the root-key short-circuit.

The bridge is synchronous (one-shot ``asyncio.run`` per request), so
the store opens a fresh connection per lookup instead of holding a
pool — a pool cannot outlive the event loop that created it. At LLM
gateway latencies (upstream calls dominate by orders of magnitude)
the per-request connect cost is noise; legacy virtual-key auth is
looked up live so spend counters and revocations are never stale.

Testability seam: ``get_store`` is the single construction point;
tests monkeypatch it with an in-memory fake.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Protocol

from opengateway.async_utils import run_sync

logger = logging.getLogger("opengateway.mojo_bridge.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS virtual_keys (
    key_id        TEXT PRIMARY KEY,
    key_hash      TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL DEFAULT '',
    team_id       TEXT,
    org_id        TEXT,
    workspace_id  TEXT,
    user_id       TEXT,
    groups        JSONB,
    role          TEXT,
    is_admin      BOOLEAN NOT NULL DEFAULT FALSE,
    models        JSONB,
    max_budget    DOUBLE PRECISION,
    budget_used   DOUBLE PRECISION NOT NULL DEFAULT 0,
    max_cost_usd  DOUBLE PRECISION,
    tpm_limit     INTEGER,
    rpm_limit     INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMPTZ
);
"""

# ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` is idempotent in Postgres ≥ 9.6.
# Run alongside ``ensure_schema`` so deployments on the pre-#4 schema pick
# up the new column without an out-of-band migration step.
_SCHEMA_MIGRATIONS = [
    "ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS max_cost_usd DOUBLE PRECISION;",
    "ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS workspace_id TEXT;",
    "ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS user_id TEXT;",
    "ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS groups JSONB;",
    "ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS role TEXT;",
]

_LOOKUP_SQL = """
SELECT key_id, name, team_id, org_id, workspace_id, user_id, groups, role,
       is_admin, models, max_budget, budget_used,
       max_cost_usd, tpm_limit, rpm_limit
FROM virtual_keys
WHERE key_hash = $1 AND revoked_at IS NULL;
"""

# Budgets are token-denominated: ``budget_used`` counts cumulative
# total tokens (prompt + completion) served to the key. A
# price-per-model dollar mapping is a deliberate follow-up — it needs
# a pricing table with a maintenance story, which is a product
# decision, not a schema decision.
_RECORD_USAGE_SQL = """
UPDATE virtual_keys
SET budget_used = budget_used + $2
WHERE key_id = $1;
"""


@dataclass(frozen=True, slots=True)
class VirtualKeyRecord:
    """One row of the ``virtual_keys`` table."""

    key_id: str
    name: str
    is_admin: bool
    models: list[str] | None
    max_budget: float | None
    budget_used: float
    max_cost_usd: float | None = None
    tpm_limit: int | None = None
    rpm_limit: int | None = None
    team_id: str | None = None
    org_id: str | None = None
    workspace_id: str | None = None
    user_id: str | None = None
    groups: list[str] | None = None
    role: str | None = None


class VirtualKeyStore(Protocol):
    """Lookup seam for virtual key records."""

    def lookup(self, key_hash: str) -> VirtualKeyRecord | None:
        """Return the record for ``key_hash``, or ``None`` if unknown
        or revoked."""
        ...

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        """Increment ``budget_used`` for ``key_id`` by ``total_tokens``.

        Implementations must be fail-open (log and swallow errors):
        usage accounting must never fail a user-facing request.
        """
        ...


def _string_list(value: str | None) -> list[str] | None:
    """Decode a JSONB column, which asyncpg returns as JSON text."""
    return None if value is None else json.loads(value)


class PostgresVirtualKeyStore:
    """asyncpg-backed store. One connection per lookup (see module docstring)."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    def lookup(self, key_hash: str) -> VirtualKeyRecord | None:
        return run_sync(self._lookup(key_hash))

    async def _lookup(self, key_hash: str) -> VirtualKeyRecord | None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute("SELECT 1")  # fail fast on bad credentials
            row = await conn.fetchrow(_LOOKUP_SQL, key_hash)
        finally:
            await conn.close()
        if row is None:
            return None
        return VirtualKeyRecord(
            key_id=row["key_id"],
            name=row["name"],
            is_admin=row["is_admin"],
            models=_string_list(row["models"]),
            max_budget=row["max_budget"],
            budget_used=row["budget_used"],
            max_cost_usd=row["max_cost_usd"],
            tpm_limit=row["tpm_limit"],
            rpm_limit=row["rpm_limit"],
            team_id=row["team_id"],
            org_id=row["org_id"],
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            groups=_string_list(row["groups"]),
            role=row["role"],
        )

    def update_key_hash(self, key_id: str, old_hash: str, new_hash: str) -> None:
        """Upgrade a legacy hash row after successful authentication (best-effort)."""
        try:
            run_sync(self._update_key_hash(key_id, old_hash, new_hash))
        except Exception:
            logger.warning("failed to upgrade key hash for %s", key_id, exc_info=True)

    async def _update_key_hash(self, key_id: str, old_hash: str, new_hash: str) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(
                """
                UPDATE virtual_keys
                SET key_hash = $3
                WHERE key_id = $1 AND key_hash = $2;
                """,
                key_id,
                old_hash,
                new_hash,
            )
        finally:
            await conn.close()

    async def ensure_schema(self) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(_SCHEMA)
            for migration in _SCHEMA_MIGRATIONS:
                await conn.execute(migration)
        finally:
            await conn.close()

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        if total_tokens <= 0:
            return
        try:
            run_sync(self._record_usage(key_id, total_tokens))
        except Exception:
            logger.warning("failed to record usage for %s", key_id, exc_info=True)

    async def _record_usage(self, key_id: str, total_tokens: int) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(_RECORD_USAGE_SQL, key_id, float(total_tokens))
        finally:
            await conn.close()


_store: VirtualKeyStore | None = None
_store_initialised = False


def get_store() -> VirtualKeyStore | None:
    """Return the configured store, or ``None`` when no database is set.

    Cached after first call. ``None`` means the deployment is
    root-key-only — the auth layer skips the DB path entirely.
    """
    global _store, _store_initialised
    if _store_initialised:
        return _store
    _store_initialised = True

    from opengateway.config import get_settings

    url = get_settings().database_url
    if not url:
        logger.info("no database_url configured; virtual key store disabled")
        _store = None
        return None
    logger.info("virtual key store: postgres")
    _store = PostgresVirtualKeyStore(str(url))
    return _store


def reset_store_cache() -> None:
    """Drop the cached store. Used by tests after monkeypatching settings."""
    global _store, _store_initialised
    _store = None
    _store_initialised = False


def record_usage_for(key_id: str, total_tokens: int) -> None:
    """Record token usage against a virtual key, best-effort.

    Skips the root key and the anonymous caller used when
    ``REQUIRE_AUTH`` is false (neither has a row) and no-store
    deployments. Never raises. Accounting must not fail requests.
    """
    if key_id in {"root", "anonymous"} or total_tokens <= 0:
        return
    from opengateway.control_plane.service import get_control_plane_service

    # Best-effort: a control-plane key may exist outside the legacy table.
    get_control_plane_service().record_key_usage(key_id, total_tokens)
    store = get_store()
    if store is None:
        return
    store.record_usage(key_id, total_tokens)
