"""Persistence for control-plane state (ADR-009, issue #138).

Uses Postgres when ``DATABASE_URL`` is configured (or
``CONTROL_PLANE_STORE=postgres``) and an embedded SQLite file otherwise.
State is a versioned JSON document so the same model is shared by both
backends and schema creation/migration stays idempotent. Mutations are
serialised by a process lock in the service layer; for multi-replica
deployments the state read-modify-write is optimistic-free but acceptable
for the control-plane write rate (shared transactional tables are tracked
as a follow-up in ADR-009).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from opengateway.config import Settings, get_settings
from opengateway.control_plane.errors import ControlPlaneStoreError

DEFAULT_CONTROL_PLANE_DB_PATH = ".opengateway/control-plane.sqlite3"
STATE_VERSION = 1

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_plane_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
"""

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_plane_state (
    id INTEGER PRIMARY KEY,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


class ControlPlaneStore(Protocol):
    kind: str

    def load(self) -> dict[str, Any] | None: ...

    def save(self, state: dict[str, Any]) -> None: ...

    def close(self) -> None: ...


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "org": {
            "id": "org_default",
            "name": "Default organisation",
            "created_at": _now_iso(),
        },
        "workspaces": {},
        "users": {},
        "invites": {},
        "role_assignments": {},
        "keys": {},
        "admin_keys": {},
        "sessions": {},
        "sso": {
            "require_sso": None,
            "group_role_map": None,
            "allowed_email_domains": None,
            "default_org_role": None,
            "groups_claim": None,
        },
        "sso_identities": {},
        "sso_auth_requests": {},
        "scim_tokens": {},
        "scim_groups": {},
        "device_codes": {},
        "audit": [],
    }


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalise_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Fill missing collections and migrate older state documents."""
    state = _default_state()
    if not raw:
        return state
    if not isinstance(raw, dict):
        raise ControlPlaneStoreError("control-plane state must be a JSON object")
    state.update(raw)
    for collection in (
        "workspaces",
        "users",
        "invites",
        "role_assignments",
        "keys",
        "admin_keys",
        "sessions",
        "sso_identities",
        "sso_auth_requests",
        "scim_tokens",
        "scim_groups",
        "device_codes",
    ):
        if not isinstance(state.get(collection), dict):
            state[collection] = {}
    if not isinstance(state.get("audit"), list):
        state["audit"] = []
    if not isinstance(state.get("org"), dict):
        state["org"] = _default_state()["org"]
    if not isinstance(state.get("sso"), dict):
        state["sso"] = _default_state()["sso"]
    else:
        defaults = _default_state()["sso"]
        for key, value in defaults.items():
            state["sso"].setdefault(key, value)
    state["version"] = STATE_VERSION
    return state


class SQLiteControlPlaneStore:
    """Embedded SQLite JSON store; one connection per operation."""

    kind = "sqlite"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        from opengateway.storage_permissions import prepare_private_sqlite_path

        prepare_private_sqlite_path(str(path))
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path),
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.execute(_SQLITE_SCHEMA)
                finally:
                    conn.close()
            except sqlite3.Error as exc:  # pragma: no cover - corrupt db
                raise ControlPlaneStoreError(f"control-plane store schema failed: {exc}") from exc

    def load(self) -> dict[str, Any] | None:
        with self._lock:
            try:
                conn = self._connect()
                try:
                    row = conn.execute(
                        "SELECT payload FROM control_plane_state WHERE id = 1"
                    ).fetchone()
                finally:
                    conn.close()
            except sqlite3.Error as exc:  # pragma: no cover - corrupt db
                raise ControlPlaneStoreError(f"control-plane store read failed: {exc}") from exc
        if row is None:
            return None
        try:
            return normalise_state(json.loads(row["payload"]))
        except json.JSONDecodeError as exc:
            raise ControlPlaneStoreError("control-plane state is not valid JSON") from exc

    def save(self, state: dict[str, Any]) -> None:
        payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO control_plane_state (id, payload, updated_at)
                        VALUES (1, ?, ?)
                        ON CONFLICT (id) DO UPDATE SET
                            payload = excluded.payload,
                            updated_at = excluded.updated_at
                        """,
                        (payload, time.time()),
                    )
                finally:
                    conn.close()
            except sqlite3.Error as exc:  # pragma: no cover
                raise ControlPlaneStoreError(f"control-plane store write failed: {exc}") from exc

    def close(self) -> None:
        return None


class PostgresControlPlaneStore:
    """Shared Postgres JSON store using asyncpg (one connection per op)."""

    kind = "postgres"

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    def load(self) -> dict[str, Any] | None:
        return asyncio.run(self._load())

    async def _load(self) -> dict[str, Any] | None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(_PG_SCHEMA)
            row = await conn.fetchrow("SELECT payload FROM control_plane_state WHERE id = 1")
        finally:
            await conn.close()
        if row is None:
            return None
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        return normalise_state(payload)

    def save(self, state: dict[str, Any]) -> None:
        asyncio.run(self._save(state))

    async def _save(self, state: dict[str, Any]) -> None:
        import asyncpg

        payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(_PG_SCHEMA)
            await conn.execute(
                """
                INSERT INTO control_plane_state (id, payload, updated_at)
                VALUES (1, $1::jsonb, now())
                ON CONFLICT (id) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    updated_at = now()
                """,
                payload,
            )
        finally:
            await conn.close()

    def close(self) -> None:
        return None


def control_plane_store_from_settings(settings: Settings | None = None) -> ControlPlaneStore:
    settings = settings or get_settings()
    mode = (settings.control_plane_store or "auto").strip().lower()
    if mode not in {"auto", "sqlite", "postgres"}:
        raise ControlPlaneStoreError("CONTROL_PLANE_STORE must be auto, sqlite or postgres")
    database_url = settings.database_url_str
    if mode == "postgres" or (mode == "auto" and database_url):
        if not database_url:
            raise ControlPlaneStoreError("CONTROL_PLANE_STORE=postgres requires DATABASE_URL")
        return PostgresControlPlaneStore(database_url)
    return SQLiteControlPlaneStore(settings.control_plane_db_path or DEFAULT_CONTROL_PLANE_DB_PATH)


async def ensure_control_plane_schema(database_url: str) -> None:
    """Create the Postgres control-plane table (used by ``migrate``)."""
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute(_PG_SCHEMA)
    finally:
        await conn.close()
