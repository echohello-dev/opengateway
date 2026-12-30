"""Stored OpenAI Responses state for ``previous_response_id`` (issue #128).

Responses are stored by default with a configurable TTL
(``RESPONSE_STORE_TTL_SECONDS``, default 24 hours). ``store: false``
skips writing. Storage backend selection mirrors request traces:

- ``REDIS_URL`` set: Redis with native key TTL.
- else ``DATABASE_URL`` set: shared Postgres table.
- else: embedded SQLite under ``RESPONSE_STORE_PATH``.

Entries are scoped to the authenticating key so one key cannot continue
another key's conversation.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from typing import Any, Protocol

from opengateway.async_utils import run_sync
from opengateway.config import Settings, get_settings

logger = logging.getLogger("opengateway.response_store")

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS responses (
    id          TEXT PRIMARY KEY,
    created_at  DOUBLE PRECISION NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL,
    key_id      TEXT NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_responses_expires ON responses (expires_at);
"""

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS response_store (
    id          TEXT PRIMARY KEY,
    created_at  DOUBLE PRECISION NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL,
    key_id      TEXT NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_response_store_expires ON response_store (expires_at);
"""


class ResponseStore(Protocol):
    def save(
        self, response_id: str, key_id: str, payload: dict[str, Any], ttl_s: float
    ) -> None: ...
    def load(self, response_id: str, key_id: str) -> dict[str, Any] | None: ...
    def delete(self, response_id: str) -> None: ...
    def purge_expired(self) -> int: ...
    def close(self) -> None: ...


class SQLiteResponseStore:
    kind = "sqlite"

    def __init__(self, path: str) -> None:
        from opengateway.secure_storage import secure_sqlite_connection
        from opengateway.storage_permissions import prepare_private_sqlite_path

        self._path = path
        prepare_private_sqlite_path(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SQLITE_SCHEMA)
            self._conn.commit()
            if path != ":memory:":
                secure_sqlite_connection(path)

    def save(self, response_id: str, key_id: str, payload: dict[str, Any], ttl_s: float) -> None:
        now = time.time()
        record = json.dumps(payload, separators=(",", ":"), default=str)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO responses (id, created_at, expires_at, key_id, payload)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    created_at=excluded.created_at,
                    expires_at=excluded.expires_at,
                    key_id=excluded.key_id,
                    payload=excluded.payload
                """,
                (response_id, now, now + max(0.0, ttl_s), key_id, record),
            )
            self._conn.commit()

    def load(self, response_id: str, key_id: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at, key_id, payload FROM responses WHERE id = ?",
                (response_id,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= now:
                self._conn.execute("DELETE FROM responses WHERE id = ?", (response_id,))
                self._conn.commit()
                return None
            if str(row["key_id"]) != key_id:
                return None
            try:
                return dict(json.loads(row["payload"]))
            except (TypeError, ValueError):
                return None

    def delete(self, response_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM responses WHERE id = ?", (response_id,))
            self._conn.commit()

    def purge_expired(self) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM responses WHERE expires_at <= ?", (time.time(),)
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class PostgresResponseStore:
    kind = "postgres"

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._schema_ready = False

    async def _ensure_schema(self, conn: Any) -> None:
        if not self._schema_ready:
            await conn.execute(_PG_SCHEMA)
            self._schema_ready = True

    def save(self, response_id: str, key_id: str, payload: dict[str, Any], ttl_s: float) -> None:
        run_sync(self._save(response_id, key_id, payload, ttl_s))

    async def _save(
        self, response_id: str, key_id: str, payload: dict[str, Any], ttl_s: float
    ) -> None:
        import asyncpg

        now = time.time()
        record = json.dumps(payload, separators=(",", ":"), default=str)
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            await conn.execute(
                """
                INSERT INTO response_store (id, created_at, expires_at, key_id, payload)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (id) DO UPDATE SET
                    created_at=EXCLUDED.created_at,
                    expires_at=EXCLUDED.expires_at,
                    key_id=EXCLUDED.key_id,
                    payload=EXCLUDED.payload
                """,
                response_id,
                now,
                now + max(0.0, ttl_s),
                key_id,
                record,
            )
        finally:
            await conn.close()

    def load(self, response_id: str, key_id: str) -> dict[str, Any] | None:
        return run_sync(self._load(response_id, key_id))

    async def _load(self, response_id: str, key_id: str) -> dict[str, Any] | None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            row = await conn.fetchrow(
                "SELECT expires_at, key_id, payload FROM response_store WHERE id = $1",
                response_id,
            )
            if row is None:
                return None
            if float(row["expires_at"]) <= time.time():
                await conn.execute("DELETE FROM response_store WHERE id = $1", response_id)
                return None
            if str(row["key_id"]) != key_id:
                return None
            try:
                return dict(json.loads(row["payload"]))
            except (TypeError, ValueError):
                return None
        finally:
            await conn.close()

    def delete(self, response_id: str) -> None:
        run_sync(self._delete(response_id))

    async def _delete(self, response_id: str) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            await conn.execute("DELETE FROM response_store WHERE id = $1", response_id)
        finally:
            await conn.close()

    def purge_expired(self) -> int:
        return run_sync(self._purge())

    async def _purge(self) -> int:
        import asyncpg

        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            status = await conn.execute(
                "DELETE FROM response_store WHERE expires_at <= $1", time.time()
            )
            try:
                return int(str(status).split()[-1])
            except (ValueError, IndexError):
                return 0
        finally:
            await conn.close()

    def close(self) -> None:  # pragma: no cover - no persistent connection
        return None


class RedisResponseStore:
    kind = "redis"

    def __init__(self, redis_url: str) -> None:
        import redis

        self._client = redis.Redis.from_url(redis_url, decode_responses=True)
        self._prefix = "opengateway:response:"

    def save(self, response_id: str, key_id: str, payload: dict[str, Any], ttl_s: float) -> None:
        record = json.dumps(
            {"key_id": key_id, "payload": payload},
            separators=(",", ":"),
            default=str,
        )
        ttl = max(1, int(ttl_s + 0.999))
        self._client.setex(f"{self._prefix}{response_id}", ttl, record)

    def load(self, response_id: str, key_id: str) -> dict[str, Any] | None:
        raw = self._client.get(f"{self._prefix}{response_id}")
        if not raw:
            return None
        try:
            envelope = json.loads(str(raw))
        except (TypeError, ValueError):
            return None
        if not isinstance(envelope, dict) or envelope.get("key_id") != key_id:
            return None
        payload = envelope.get("payload")
        return dict(payload) if isinstance(payload, dict) else None

    def delete(self, response_id: str) -> None:
        self._client.delete(f"{self._prefix}{response_id}")

    def purge_expired(self) -> int:
        # Redis expires keys natively; nothing to scan.
        return 0

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()


_store: ResponseStore | None = None
_store_key: tuple[Any, ...] | None = None
_store_lock = threading.Lock()


def _backend(settings: Settings) -> ResponseStore:
    selected = (settings.response_store or "auto").strip().lower()
    if selected == "redis" and settings.redis_url_str:
        return RedisResponseStore(settings.redis_url_str)
    if selected == "postgres" and settings.database_url_str:
        return PostgresResponseStore(settings.database_url_str)
    if selected == "sqlite":
        return SQLiteResponseStore(settings.response_store_path)
    if settings.redis_url_str:
        return RedisResponseStore(settings.redis_url_str)
    if settings.database_url_str:
        return PostgresResponseStore(settings.database_url_str)
    return SQLiteResponseStore(settings.response_store_path)


def get_response_store(settings: Settings | None = None) -> ResponseStore:
    settings = settings or get_settings()
    global _store, _store_key
    key = (
        settings.redis_url_str,
        settings.database_url_str,
        settings.response_store_path,
        settings.response_store,
    )
    with _store_lock:
        if _store is not None and _store_key == key:
            return _store
        if _store is not None:
            try:
                _store.close()
            except Exception:  # pragma: no cover - defensive
                logger.debug("closing prior response store failed", exc_info=True)
        _store = _backend(settings)
        _store_key = key
        return _store


_purge_state_lock = threading.Lock()
_last_purge_monotonic = 0.0


def reset_response_purge_state() -> None:
    """Reset automatic purge throttling. Used by tests."""
    global _last_purge_monotonic
    with _purge_state_lock:
        _last_purge_monotonic = 0.0


def purge_expired_responses(
    *,
    force: bool = False,
    settings: Settings | None = None,
    store: ResponseStore | None = None,
) -> int:
    """Purge expired stored responses, throttled by the configured interval."""
    global _last_purge_monotonic
    settings = settings or get_settings()
    interval = max(0.0, float(settings.response_store_purge_interval_seconds))
    now = time.monotonic()
    with _purge_state_lock:
        if (
            not force
            and interval > 0.0
            and _last_purge_monotonic != 0.0
            and now - _last_purge_monotonic < interval
        ):
            return 0
        _last_purge_monotonic = now
    try:
        target = store or get_response_store(settings)
        return int(target.purge_expired())
    except Exception:
        logger.warning("response_store_purge_failed", exc_info=True)
        return 0


def reset_response_store_cache() -> None:
    global _store, _store_key, _last_purge_monotonic
    with _store_lock:
        if _store is not None:
            import contextlib

            with contextlib.suppress(Exception):
                _store.close()
        _store = None
        _store_key = None
    with _purge_state_lock:
        _last_purge_monotonic = 0.0
