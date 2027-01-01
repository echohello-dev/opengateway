"""Control-plane audit log (ADR-010, issue #142).

Records configuration/access mutations and authentication attempts. Model
request bodies, prompts and provider responses are never written here.
Entries carry actor, action, target and an ISO-8601 UTC timestamp, with
configurable age and count/event retention limits.

Storage mirrors the trace store: embedded SQLite by default, shared
Postgres when ``DATABASE_URL`` is configured (or ``AUDIT_STORE=postgres``).
Audit write/read failures are logged and never fail a request.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from opengateway.async_utils import run_sync
from opengateway.config import Settings, get_settings

logger = logging.getLogger("opengateway.audit")

DEFAULT_SQLITE_PATH = ".opengateway/audit.sqlite3"
DEFAULT_RETENTION_DAYS = 365.0
DEFAULT_MAX_EVENTS = 100_000


_state_lock = threading.Lock()
_degraded = False
_last_error: str | None = None
_last_sweep_monotonic = 0.0
_store_lock = threading.Lock()
_store: AuditStore | None = None
_store_key: tuple[Any, ...] | None = None


def reset_audit_state() -> None:
    """Reset audit health/runtime state. Used by tests."""
    global _degraded, _last_error, _last_sweep_monotonic
    with _state_lock:
        _degraded = False
        _last_error = None
        _last_sweep_monotonic = 0.0


def _mark_degraded(exc: BaseException) -> None:
    global _degraded, _last_error
    with _state_lock:
        _degraded = True
        _last_error = type(exc).__name__
    # The message may name hosts or paths, so it stays in the server log.
    logger.warning("audit_store_degraded", exc_info=exc)


def _mark_ok() -> None:
    global _degraded, _last_error
    with _state_lock:
        _degraded = False
        _last_error = None


def _is_degraded() -> bool:
    with _state_lock:
        return _degraded


def _last_error_value() -> str | None:
    with _state_lock:
        return _last_error


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class AuditRetentionPolicy:
    max_age_days: float = DEFAULT_RETENTION_DAYS
    max_events: int | None = DEFAULT_MAX_EVENTS
    max_count: int | None = None

    @property
    def max_age_seconds(self) -> float:
        return max(0.0, float(self.max_age_days)) * 86400.0

    @property
    def effective_max_events(self) -> int | None:
        limits = [
            max(0, int(value)) for value in (self.max_events, self.max_count) if value is not None
        ]
        return min(limits) if limits else None


class AuditStore(Protocol):
    kind: str

    def insert(self, event: Mapping[str, Any]) -> None: ...

    def list_events(
        self,
        *,
        limit: int = 100,
        actor: str | None = None,
        action: str | None = None,
        target: str | None = None,
        workspace_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]: ...

    def sweep(self, now: float | None = None) -> int: ...

    def close(self) -> None: ...


def _serialise_details(details: Mapping[str, Any] | None) -> str:
    if not details:
        return "{}"
    try:
        return json.dumps(dict(details), ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _event_row(event: Mapping[str, Any]) -> tuple[Any, ...]:
    timestamp = str(event.get("timestamp") or _iso_now())
    created = event.get("created_at")
    if created is not None:
        try:
            created_at = float(created)
        except (TypeError, ValueError):
            created_at = _parse_timestamp(timestamp) or time.time()
    else:
        created_at = _parse_timestamp(timestamp) or time.time()
    details = event.get("details")
    details_json = (
        details
        if isinstance(details, str)
        else _serialise_details(details if isinstance(details, Mapping) else None)
    )
    return (
        created_at,
        timestamp,
        str(event.get("actor") or "unknown"),
        str(event.get("action") or "unknown"),
        str(event.get("target") or ""),
        str(event.get("outcome") or "success"),
        event.get("workspace_id"),
        event.get("request_id"),
        details_json,
    )


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    try:
        details = json.loads(row["details"] or "{}")
    except (TypeError, json.JSONDecodeError):
        details = {}
    event: dict[str, Any] = {
        "id": row["id"],
        "timestamp": row["timestamp"],
        "created_at": row["created_at"],
        "actor": row["actor"],
        "action": row["action"],
        "target": row["target"],
        "outcome": row["outcome"],
        "workspace_id": row["workspace_id"],
        "request_id": row["request_id"],
        "details": details,
    }
    return event


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   DOUBLE PRECISION NOT NULL,
    timestamp    TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    target       TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    workspace_id TEXT,
    request_id   TEXT,
    details      TEXT NOT NULL
);
"""

_SQLITE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log (created_at);",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log (action);",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log (actor);",
)


class SQLiteAuditStore:
    """Embedded SQLite audit log. Per-replica unless the file is shared."""

    kind = "sqlite"

    def __init__(self, path: str, retention: AuditRetentionPolicy | None = None) -> None:
        from opengateway.secure_storage import secure_sqlite_connection
        from opengateway.storage_permissions import prepare_private_sqlite_path

        self.path = path
        self.retention = retention or AuditRetentionPolicy()
        prepare_private_sqlite_path(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            path,
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(_SQLITE_SCHEMA)
            for index in _SQLITE_INDEXES:
                self._conn.execute(index)
            if path != ":memory:":
                secure_sqlite_connection(path)

    def insert(self, event: Mapping[str, Any]) -> None:
        created_at, timestamp, actor, action, target, outcome, workspace_id, request_id, details = (
            _event_row(event)
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_log
                (created_at, timestamp, actor, action, target, outcome,
                 workspace_id, request_id, details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    timestamp,
                    actor,
                    action,
                    target,
                    outcome,
                    workspace_id,
                    request_id,
                    details,
                ),
            )

    def list_events(
        self,
        *,
        limit: int = 100,
        actor: str | None = None,
        action: str | None = None,
        target: str | None = None,
        workspace_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        if workspace_ids is not None and not workspace_ids:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("actor", actor),
            ("action", action),
            ("target", target),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if workspace_ids is not None:
            placeholders = ", ".join("?" for _ in workspace_ids)
            clauses.append(f"workspace_id IN ({placeholders})")
            params.extend(sorted(workspace_ids))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM audit_log {where} ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [_row_to_event(row) for row in rows]

    def sweep(self, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        deleted = 0
        policy = self.retention
        with self._lock:
            conn = self._conn
            if policy.max_age_days > 0:
                cutoff = now - policy.max_age_seconds
                cur = conn.execute("DELETE FROM audit_log WHERE created_at < ?", (cutoff,))
                deleted += max(cur.rowcount, 0)
            max_events = policy.effective_max_events
            if max_events is not None:
                cur = conn.execute(
                    """
                    DELETE FROM audit_log WHERE id IN (
                        SELECT id FROM audit_log
                        ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (max_events,),
                )
                deleted += max(cur.rowcount, 0)
        return deleted

    def stats(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS count FROM audit_log").fetchone()
        return {"count": int(row["count"])}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id           BIGSERIAL PRIMARY KEY,
    created_at   DOUBLE PRECISION NOT NULL,
    timestamp    TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    target       TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    workspace_id TEXT,
    request_id   TEXT,
    details      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log (created_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log (action);
CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log (actor);
"""


class PostgresAuditStore:
    """Shared Postgres audit log using asyncpg (one connection per op)."""

    kind = "postgres"

    def __init__(self, database_url: str, retention: AuditRetentionPolicy | None = None) -> None:
        self._database_url = database_url
        self.retention = retention or AuditRetentionPolicy()
        self._schema_ready = False

    async def _ensure_schema(self, conn: Any) -> None:
        if not self._schema_ready:
            await conn.execute(_PG_SCHEMA)
            self._schema_ready = True

    def insert(self, event: Mapping[str, Any]) -> None:
        run_sync(self._insert(event))

    async def _insert(self, event: Mapping[str, Any]) -> None:
        import asyncpg

        created_at, timestamp, actor, action, target, outcome, workspace_id, request_id, details = (
            _event_row(event)
        )
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            await conn.execute(
                """
                INSERT INTO audit_log
                (created_at, timestamp, actor, action, target, outcome,
                 workspace_id, request_id, details)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                created_at,
                timestamp,
                actor,
                action,
                target,
                outcome,
                workspace_id,
                request_id,
                details,
            )
        finally:
            await conn.close()

    def list_events(
        self,
        *,
        limit: int = 100,
        actor: str | None = None,
        action: str | None = None,
        target: str | None = None,
        workspace_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        return run_sync(
            self._list_events(
                limit=limit,
                actor=actor,
                action=action,
                target=target,
                workspace_ids=workspace_ids,
            )
        )

    async def _list_events(
        self,
        *,
        limit: int = 100,
        actor: str | None = None,
        action: str | None = None,
        target: str | None = None,
        workspace_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        import asyncpg

        limit = max(1, min(int(limit), 1000))
        if workspace_ids is not None and not workspace_ids:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("actor", actor),
            ("action", action),
            ("target", target),
        ):
            if value is not None:
                params.append(value)
                clauses.append(f"{column} = ${len(params)}")
        if workspace_ids is not None:
            start = len(params) + 1
            params.extend(sorted(workspace_ids))
            placeholders = ", ".join(
                f"${index}" for index in range(start, start + len(workspace_ids))
            )
            clauses.append(f"workspace_id IN ({placeholders})")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = (
            f"SELECT * FROM audit_log {where} "
            f"ORDER BY created_at DESC, id DESC LIMIT ${len(params)}"
        )
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            rows = await conn.fetch(query, *params)
        finally:
            await conn.close()
        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                details = json.loads(row["details"] or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {}
            events.append(
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "created_at": row["created_at"],
                    "actor": row["actor"],
                    "action": row["action"],
                    "target": row["target"],
                    "outcome": row["outcome"],
                    "workspace_id": row["workspace_id"],
                    "request_id": row["request_id"],
                    "details": details,
                }
            )
        return events

    def sweep(self, now: float | None = None) -> int:
        return run_sync(self._sweep(now))

    async def _sweep(self, now: float | None = None) -> int:
        import asyncpg

        now = time.time() if now is None else float(now)
        deleted = 0
        policy = self.retention
        conn = await asyncpg.connect(self._database_url)
        try:
            await self._ensure_schema(conn)
            if policy.max_age_days > 0:
                status = await conn.execute(
                    "DELETE FROM audit_log WHERE created_at < $1",
                    now - policy.max_age_seconds,
                )
                deleted += _rowcount(status)
            max_events = policy.effective_max_events
            if max_events is not None:
                status = await conn.execute(
                    """
                    DELETE FROM audit_log WHERE id IN (
                        SELECT id FROM audit_log
                        ORDER BY created_at DESC, id DESC OFFSET $1
                    )
                    """,
                    max_events,
                )
                deleted += _rowcount(status)
        finally:
            await conn.close()
        return deleted

    def close(self) -> None:  # pragma: no cover - no persistent connection
        return None


def _rowcount(status: str) -> int:
    try:
        return int(str(status).split()[-1])
    except (ValueError, IndexError):
        return 0


def _retention_from_settings(settings: Settings) -> AuditRetentionPolicy:
    return AuditRetentionPolicy(
        max_age_days=settings.audit_retention_days,
        max_events=settings.audit_retention_max_events,
        max_count=settings.audit_retention_max_count,
    )


def _backend_kind(settings: Settings) -> str:
    choice = (settings.audit_store or "auto").strip().lower()
    if choice in {"postgres", "postgresql"}:
        return "postgres"
    if choice in {"sqlite", "embedded", "local"}:
        return "sqlite"
    return "postgres" if settings.database_url_str else "sqlite"


def _store_cache_key(settings: Settings) -> tuple[Any, ...]:
    kind = _backend_kind(settings)
    retention = (
        settings.audit_retention_days,
        settings.audit_retention_max_events,
        settings.audit_retention_max_count,
    )
    if kind == "postgres":
        return (kind, settings.database_url_str, retention)
    return (kind, os.path.abspath(settings.audit_db_path), retention)


def get_audit_store(settings: Settings | None = None) -> AuditStore:
    global _store, _store_key
    settings = settings or get_settings()
    key = _store_cache_key(settings)
    with _store_lock:
        if _store is not None and _store_key == key:
            return _store
        if _store is not None:
            with contextlib.suppress(Exception):
                _store.close()
        retention = _retention_from_settings(settings)
        if key[0] == "postgres":
            url = settings.database_url_str
            if not url:
                raise RuntimeError("AUDIT_STORE=postgres requires DATABASE_URL")
            store: AuditStore = PostgresAuditStore(url, retention)
        else:
            store = SQLiteAuditStore(settings.audit_db_path, retention)
        _store = store
        _store_key = key
        return store


def reset_audit_store_cache() -> None:
    global _store, _store_key
    with _store_lock:
        if _store is not None:
            with contextlib.suppress(Exception):
                _store.close()
        _store = None
        _store_key = None


def _maybe_sweep(store: AuditStore, settings: Settings) -> None:
    global _last_sweep_monotonic
    interval = max(0.0, float(settings.audit_sweep_interval_seconds))
    now = time.monotonic()
    with _state_lock:
        due = interval <= 0.0 or _last_sweep_monotonic == 0.0
        if due:
            _last_sweep_monotonic = now
        elif now - _last_sweep_monotonic >= interval:
            due = True
            _last_sweep_monotonic = now
    if not due:
        return
    sweep_fn = getattr(store, "sweep", None)
    if sweep_fn is None:
        return
    try:
        sweep_fn()
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("audit_retention_sweep_failed error_type=%s", type(exc).__name__)


def record_audit_event(
    actor: str,
    action: str,
    target: str,
    *,
    outcome: str = "success",
    details: Mapping[str, Any] | None = None,
    workspace_id: str | None = None,
    request_id: str | None = None,
    timestamp: str | None = None,
    store: AuditStore | None = None,
) -> bool:
    """Best-effort audit write. Never raises; failures are logged."""
    try:
        settings = get_settings()
        if not settings.audit_enabled:
            return False
        event: dict[str, Any] = {
            "timestamp": timestamp or _iso_now(),
            "actor": actor or "unknown",
            "action": action,
            "target": target,
            "outcome": outcome,
            "details": dict(details) if details else {},
            "workspace_id": workspace_id,
            "request_id": request_id,
        }
        if "created_at" not in event:
            event["created_at"] = time.time()
        target_store = store or get_audit_store(settings)
        target_store.insert(event)
        _maybe_sweep(target_store, settings)
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning(
            "audit_store_write_failed action=%s error_type=%s",
            action,
            type(exc).__name__,
        )
        return False
    _mark_ok()
    return True


def sweep_retention(
    *,
    now: float | None = None,
    store: AuditStore | None = None,
    settings: Settings | None = None,
) -> int:
    """Run an audit retention sweep independent of request writes."""
    settings = settings or get_settings()
    try:
        target_store = store or get_audit_store(settings)
        sweep_fn = getattr(target_store, "sweep", None)
        if sweep_fn is None:
            return 0
        deleted = int(sweep_fn(now))
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("audit_retention_sweep_failed error_type=%s", type(exc).__name__)
        return 0
    _mark_ok()
    return deleted


def list_audit_events(
    *,
    limit: int = 100,
    actor: str | None = None,
    action: str | None = None,
    target: str | None = None,
    workspace_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    settings = get_settings()
    try:
        store = get_audit_store(settings)
        events = store.list_events(
            limit=limit,
            actor=actor,
            action=action,
            target=target,
            workspace_ids=workspace_ids,
        )
    except Exception as exc:
        _mark_degraded(exc)
        logger.warning("audit_store_read_failed error_type=%s", type(exc).__name__)
        raise
    max_age_days = float(settings.audit_retention_days)
    if max_age_days > 0:
        cutoff = time.time() - max_age_days * 86400.0
        events = [
            event
            for event in events
            if not isinstance(event.get("created_at"), (int, float))
            or float(event["created_at"]) >= cutoff
        ]
    _mark_ok()
    return events


log_audit_event = record_audit_event


def audit_status(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    state = "disabled"
    if settings.audit_enabled:
        try:
            get_audit_store(settings)
        except Exception as exc:
            _mark_degraded(exc)
        state = "degraded" if _is_degraded() else "ok"
    return {
        "state": state,
        "enabled": bool(settings.audit_enabled),
        "backend": _backend_kind(settings),
        "retention": {
            "max_age_days": settings.audit_retention_days,
            "max_events": settings.audit_retention_max_events,
            "max_count": settings.audit_retention_max_count,
        },
        "last_error": _last_error_value(),
    }
