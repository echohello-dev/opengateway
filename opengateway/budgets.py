"""Multi-scope budgets, UTC windows, limits and concurrency caps (ADR-008).

This module owns the budget model, the durable spend ledger and the
pre-dispatch evaluation shared by the FastAPI dev server and the Mojo
bridge. Storage uses embedded SQLite by default (``BUDGET_DB_PATH``) and
Postgres when ``DATABASE_URL`` is configured, following the trace store
pattern: storage failures are logged and never fail a model request.

Budget semantics:

- Scopes: ``key``, ``person``, ``model``, ``workspace``, ``organisation``
  and ``group``. Per-key defaults use ``scope=key, target=*`` with
  optional ``workspace_id`` / ``org_id`` qualifiers; group defaults use
  ``scope=group, target=*``.
- Windows: ``day`` (00:00 UTC), ``week`` (Monday 00:00 UTC), ``month``
  (1st 00:00 UTC) and ``total`` (from budget creation, never resets).
- Modes: ``refuse`` (default) or ``alert``. Alert-only budgets never
  refuse and never surface in response headers.
- Amounts for workspace, organisation, model and group budgets are never
  exposed to inference callers; only key and person scopes are visible.

The ledger records settled cost when ``occurred_at`` is the time the
request was accepted. Before dispatch every refusing budget checks the
worst-case cost of the request for all scopes (amounts stay hidden for
non-key/person scopes) and atomically reserves that estimate in the shared
store so concurrent requests and multiple replicas cannot oversubscribe a
cap. Settlement inserts the spend record and releases the reservation.
When the ledger is unavailable pre-dispatch checks fail closed with
``503 limits_unavailable``; failed settlements spool durably to a local
JSON-lines file and retry idempotently.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast

from opengateway.config import Settings, get_settings
from opengateway.errors import (
    BudgetExceededError,
    InvalidRequestError,
    LimitsUnavailableError,
    PriceUnavailableError,
    RateLimitedError,
)
from opengateway.secure_storage import secure_sqlite_connection

logger = logging.getLogger("opengateway.budgets")

SCOPES = frozenset({"key", "person", "model", "workspace", "organisation", "group"})
WINDOWS = frozenset({"day", "week", "month", "total"})
MODES = frozenset({"refuse", "alert"})
UNKNOWN_PRICE_MODES = frozenset({"deny", "allow"})
VISIBLE_SCOPES = frozenset({"key", "person"})

_SCOPE_ALIASES = {
    "organization": "organisation",
    "org": "organisation",
    "key_default": "key",
    "group_default": "group",
}
_UNKNOWN_ALIASES = {"refuse": "deny", "forbid": "deny", "deny": "deny", "allow": "allow"}

DEFAULT_SQLITE_PATH = ".opengateway/budgets.sqlite3"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


# ── Time helpers ────────────────────────────────────────────────────────────


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(value: str | None, fallback: datetime | None = None) -> datetime:
    if not value:
        return fallback or _EPOCH
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback or _EPOCH
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_iso_safe(value: str | None, fallback: datetime | None = None) -> datetime:
    return _parse_iso(value, fallback=fallback)


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_iso() -> str:
    return _iso_z(now_utc())


def utc_window(
    window: str, now: datetime | None = None, created_at: str | None = None
) -> tuple[datetime, datetime | None, str, str | None]:
    """Return ``(start, end, period_key, resets_at)`` for a UTC window."""
    moment = (now or now_utc()).astimezone(UTC)
    if window == "day":
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return start, end, f"day:{start.date().isoformat()}", _iso_z(end)
    if window == "week":
        day_start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day_start - timedelta(days=day_start.weekday())
        end = start + timedelta(days=7)
        iso_year, iso_week, _ = start.isocalendar()
        return start, end, f"week:{iso_year}-W{iso_week:02d}", _iso_z(end)
    if window == "month":
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
        return start, end, f"month:{start.year:04d}-{start.month:02d}", _iso_z(end)
    if window == "total":
        start = _parse_iso(created_at, fallback=_EPOCH)
        return start, None, "total", None
    raise InvalidRequestError(f"invalid budget window: {window}")


# ── Models ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Budget:
    id: str
    scope: str
    target: str
    window: str
    limit_usd: float
    on_limit: str = "refuse"
    unknown_price: str = "deny"
    thresholds: tuple[float, ...] = ()
    workspace_id: str | None = None
    org_id: str | None = None
    legacy: bool = False
    created_at: str = ""
    updated_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def visible(self) -> bool:
        return self.scope in VISIBLE_SCOPES

    def to_admin_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope,
            "target": self.target,
            "window": self.window,
            "limit_usd": self.limit_usd,
            "on_limit": self.on_limit,
            "mode": self.on_limit,
            "unknown_price": self.unknown_price,
            "thresholds": list(self.thresholds),
            "workspace_id": self.workspace_id,
            "org_id": self.org_id,
            "legacy": self.legacy,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": self.metadata,
        }


@dataclass(frozen=True, slots=True)
class SpendRecord:
    id: str
    occurred_at: str
    accepted_at: str
    key_id: str | None
    person_id: str | None
    model: str | None
    workspace_id: str | None
    org_id: str | None
    groups: tuple[str, ...]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    priced: bool
    request_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "occurred_at": self.occurred_at,
            "accepted_at": self.accepted_at,
            "key_id": self.key_id,
            "person_id": self.person_id,
            "model": self.model,
            "workspace_id": self.workspace_id,
            "org_id": self.org_id,
            "groups": list(self.groups),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "priced": self.priced,
            "request_id": self.request_id,
            "metadata": self.metadata,
        }


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    """One active pre-dispatch worst-case reservation against a budget."""

    id: str
    group_id: str
    budget_id: str
    cost_usd: float
    accepted_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class LimitContext:
    key_id: str
    person_id: str | None = None
    workspace_id: str | None = None
    org_id: str | None = None
    groups: tuple[str, ...] = ()
    model: str | None = None
    role: str | None = None
    is_admin: bool = False
    max_budget: float | None = None
    budget_used: float = 0.0
    max_cost_usd: float | None = None
    rpm_limit: int | None = None
    tpm_limit: int | None = None

    @classmethod
    def from_auth(cls, auth: Any, model: str | None = None) -> LimitContext:
        user_id = getattr(auth, "user_id", None) or getattr(auth, "person_id", None)
        workspace_id = getattr(auth, "workspace_id", None) or getattr(auth, "team_id", None)
        groups = tuple(str(group) for group in (getattr(auth, "groups", None) or ()))
        return cls(
            key_id=str(getattr(auth, "key_id", "root")),
            person_id=str(user_id) if user_id else str(getattr(auth, "key_id", "root")),
            workspace_id=str(workspace_id) if workspace_id else None,
            org_id=str(auth.org_id) if getattr(auth, "org_id", None) else None,
            groups=groups,
            model=model,
            role=getattr(auth, "role", None),
            is_admin=bool(getattr(auth, "is_admin", False)),
            max_budget=getattr(auth, "max_budget", None),
            budget_used=float(getattr(auth, "budget_used", 0.0) or 0.0),
            max_cost_usd=getattr(auth, "max_cost_usd", None),
            rpm_limit=getattr(auth, "rpm_limit", None),
            tpm_limit=getattr(auth, "tpm_limit", None),
        )

    def with_model(self, model: str | None) -> LimitContext:
        return LimitContext(
            key_id=self.key_id,
            person_id=self.person_id,
            workspace_id=self.workspace_id,
            org_id=self.org_id,
            groups=self.groups,
            model=model,
            role=self.role,
            is_admin=self.is_admin,
            max_budget=self.max_budget,
            budget_used=self.budget_used,
            max_cost_usd=self.max_cost_usd,
            rpm_limit=self.rpm_limit,
            tpm_limit=self.tpm_limit,
        )


@dataclass(frozen=True, slots=True)
class PriceInfo:
    input_per_1k: float
    output_per_1k: float
    known: bool


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    budget: Budget
    spent_usd: float
    limit_usd: float
    remaining_usd: float
    resets_at: str | None
    period_key: str
    window_start: str
    window_end: str | None
    visible: bool = True

    @property
    def tightness(self) -> tuple[float, float, str]:
        ratio = self.remaining_usd / self.limit_usd if self.limit_usd > 0 else 0.0
        return (ratio, self.remaining_usd, self.budget.id)

    def limit_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scope": self.budget.scope,
            "window": self.budget.window,
            "resets_at": self.resets_at,
        }
        if self.visible:
            payload["limit_usd"] = round(self.limit_usd, 10)
            payload["spent_usd"] = round(self.spent_usd, 10)
        return payload

    def public_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.budget.id,
            "scope": self.budget.scope,
            "target": self.budget.target,
            "window": self.budget.window,
            "mode": self.budget.on_limit,
            "on_limit": self.budget.on_limit,
            "unknown_price": self.budget.unknown_price,
            "thresholds": list(self.budget.thresholds),
            "resets_at": self.resets_at,
            "period": self.period_key,
            "visible": self.visible,
            "legacy": self.budget.legacy,
        }
        if self.visible:
            payload.update(
                {
                    "limit_usd": round(self.limit_usd, 10),
                    "spent_usd": round(self.spent_usd, 10),
                    "remaining_usd": round(max(0.0, self.remaining_usd), 10),
                }
            )
        return payload


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    statuses: tuple[BudgetStatus, ...]
    headers: dict[str, str]
    has_budget: bool
    reservation_id: str | None = None

    @property
    def applicable_budgets(self) -> tuple[Budget, ...]:
        return tuple(status.budget for status in self.statuses)


# ── Budget matching and validation ──────────────────────────────────────────


def validate_output_token_cap(body: dict[str, Any]) -> None:
    """Reject requests whose requested output exceeds the configured cap."""
    cap = int(get_settings().max_request_output_tokens)
    if cap <= 0:
        return
    for name in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = body.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value > cap:
            raise InvalidRequestError(f"{name} exceeds maximum of {cap} tokens", param=name)


def normalize_scope(scope: str) -> str:
    normalized = str(scope or "").strip().lower().replace("-", "_")
    normalized = _SCOPE_ALIASES.get(normalized, normalized)
    if normalized not in SCOPES:
        raise InvalidRequestError(f"invalid budget scope: {scope}")
    return normalized


def _matches_qualifiers(budget: Budget, *, workspace_id: str | None, org_id: str | None) -> bool:
    if budget.workspace_id and budget.workspace_id != "*" and budget.workspace_id != workspace_id:
        return False
    return not (budget.org_id and budget.org_id != "*" and budget.org_id != org_id)


def _target_matches(target: str, value: str | None) -> bool:
    if target in ("*", "", "all"):
        return True
    return value is not None and target == value


def budget_applies(budget: Budget, ctx: LimitContext, model: str | None = None) -> bool:
    if budget.scope != "model":
        if not _matches_qualifiers(budget, workspace_id=ctx.workspace_id, org_id=ctx.org_id):
            return False
    else:
        if not _matches_qualifiers(budget, workspace_id=ctx.workspace_id, org_id=ctx.org_id):
            return False
    if budget.scope == "key":
        return _target_matches(budget.target, ctx.key_id)
    if budget.scope == "person":
        return _target_matches(budget.target, ctx.person_id)
    if budget.scope == "model":
        requested = model if model is not None else ctx.model
        if budget.target in ("*", "", "all"):
            return True
        return requested is not None and budget.target in (requested, ctx.model)
    if budget.scope == "workspace":
        return budget.target not in ("", "*") and budget.target == ctx.workspace_id
    if budget.scope == "organisation":
        return budget.target not in ("", "*") and budget.target == ctx.org_id
    if budget.scope == "group":
        if budget.target in ("*", "", "all"):
            return bool(ctx.groups)
        return budget.target in ctx.groups
    return False


def budget_reaches_key(budget: Budget, ctx: LimitContext) -> bool:
    """Applicability for ``GET /v1/limits`` (model budgets match any model)."""
    if not _matches_qualifiers(budget, workspace_id=ctx.workspace_id, org_id=ctx.org_id):
        return False
    if budget.scope == "key":
        return _target_matches(budget.target, ctx.key_id)
    if budget.scope == "person":
        return _target_matches(budget.target, ctx.person_id)
    if budget.scope == "model":
        return True
    if budget.scope == "workspace":
        return budget.target not in ("", "*") and budget.target == ctx.workspace_id
    if budget.scope == "organisation":
        return budget.target not in ("", "*") and budget.target == ctx.org_id
    if budget.scope == "group":
        if budget.target in ("*", "", "all"):
            return bool(ctx.groups)
        return budget.target in ctx.groups
    return False


def budget_matches_spend(budget: Budget, spend: SpendRecord) -> bool:
    if not _matches_qualifiers(budget, workspace_id=spend.workspace_id, org_id=spend.org_id):
        return False
    if budget.scope == "key":
        if budget.target in ("*", "", "all"):
            return bool(spend.key_id)
        return spend.key_id == budget.target
    if budget.scope == "person":
        if budget.target in ("*", "", "all"):
            return bool(spend.person_id)
        return spend.person_id == budget.target
    if budget.scope == "model":
        if budget.target in ("*", "", "all"):
            return bool(spend.model)
        return spend.model == budget.target
    if budget.scope == "workspace":
        return spend.workspace_id == budget.target
    if budget.scope == "organisation":
        return spend.org_id == budget.target
    if budget.scope == "group":
        if budget.target in ("*", "", "all"):
            return bool(spend.groups)
        return budget.target in spend.groups
    return False


def _normalize_unknown_price(value: str | None) -> str:
    normalized = _UNKNOWN_ALIASES.get(str(value or "deny").strip().lower())
    if normalized is None:
        raise InvalidRequestError(f"invalid unknown_price mode: {value}")
    return normalized


def _normalize_thresholds(value: list[float] | tuple[float, ...] | None) -> tuple[float, ...]:
    if value is None:
        return ()
    thresholds: list[float] = []
    for item in value:
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"invalid alert threshold: {item}") from exc
        if number <= 0:
            raise InvalidRequestError("alert thresholds must be positive percentages")
        if number not in thresholds:
            thresholds.append(number)
    return tuple(sorted(thresholds))


def _validate_budget_fields(
    *,
    scope: str,
    target: str | None,
    window: str,
    limit_usd: float,
    on_limit: str,
    unknown_price: str | None,
    thresholds: list[float] | tuple[float, ...] | None,
    workspace_id: str | None,
    org_id: str | None,
) -> tuple[str, str, str, float, str, str, tuple[float, ...], str | None, str | None]:
    norm_scope = normalize_scope(scope)
    norm_window = str(window or "total").strip().lower()
    if norm_window not in WINDOWS:
        raise InvalidRequestError(f"invalid budget window: {window}")
    try:
        limit = float(limit_usd)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("limit_usd must be a number") from exc
    if limit <= 0:
        raise InvalidRequestError("limit_usd must be greater than zero")
    norm_mode = str(on_limit or "refuse").strip().lower()
    if norm_mode not in MODES:
        raise InvalidRequestError(f"invalid budget mode: {on_limit}")
    norm_unknown = _normalize_unknown_price(unknown_price)
    norm_target = (str(target).strip() if target is not None else "") or ""
    if norm_scope == "workspace" and not norm_target:
        norm_target = workspace_id or ""
    if norm_scope == "organisation" and not norm_target:
        norm_target = org_id or ""
    if norm_scope in {"workspace", "organisation"} and not norm_target:
        raise InvalidRequestError(f"{norm_scope} budget requires a target")
    if not norm_target:
        norm_target = "*"
    return (
        norm_scope,
        norm_target,
        norm_window,
        limit,
        norm_mode,
        norm_unknown,
        _normalize_thresholds(thresholds),
        workspace_id,
        org_id,
    )


# ── Persistence ─────────────────────────────────────────────────────────────

_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS governance_budgets (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        target TEXT NOT NULL,
        "window" TEXT NOT NULL,
        limit_usd DOUBLE PRECISION NOT NULL,
        on_limit TEXT NOT NULL DEFAULT 'refuse',
        unknown_price TEXT NOT NULL DEFAULT 'deny',
        thresholds TEXT,
        workspace_id TEXT,
        org_id TEXT,
        legacy INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        metadata TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS governance_spend (
        id TEXT PRIMARY KEY,
        occurred_at TEXT NOT NULL,
        accepted_at TEXT NOT NULL,
        key_id TEXT,
        person_id TEXT,
        model TEXT,
        workspace_id TEXT,
        org_id TEXT,
        groups TEXT,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        priced INTEGER NOT NULL DEFAULT 1,
        request_id TEXT,
        metadata TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS governance_spend_occurred ON governance_spend(occurred_at)",
    "CREATE INDEX IF NOT EXISTS governance_spend_key ON governance_spend(key_id)",
    "CREATE INDEX IF NOT EXISTS governance_spend_model ON governance_spend(model)",
    """
    CREATE TABLE IF NOT EXISTS governance_reservations (
        id TEXT PRIMARY KEY,
        group_id TEXT NOT NULL,
        budget_id TEXT NOT NULL,
        cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        accepted_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS governance_reservations_group ON governance_reservations(group_id)",
    "CREATE INDEX IF NOT EXISTS governance_reservations_budget ON governance_reservations(budget_id)",
    """
    CREATE TABLE IF NOT EXISTS governance_alerts (
        id TEXT PRIMARY KEY,
        budget_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        target TEXT,
        "window" TEXT NOT NULL,
        period_key TEXT NOT NULL,
        window_start TEXT,
        window_end TEXT,
        resets_at TEXT,
        thresholds TEXT,
        threshold_percent DOUBLE PRECISION NOT NULL,
        limit_usd DOUBLE PRECISION NOT NULL,
        spent_usd DOUBLE PRECISION NOT NULL,
        message TEXT,
        key_id TEXT,
        person_id TEXT,
        model TEXT,
        workspace_id TEXT,
        org_id TEXT,
        groups TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS governance_alerts_budget ON governance_alerts(budget_id, period_key)",
    """
    CREATE TABLE IF NOT EXISTS governance_alert_reads (
        alert_id TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        read_at TEXT NOT NULL,
        PRIMARY KEY (alert_id, actor_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS governance_alert_channels (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        config TEXT NOT NULL,
        recipient_role TEXT NOT NULL DEFAULT 'admin',
        workspace_id TEXT,
        org_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS governance_alert_deliveries (
        id TEXT PRIMARY KEY,
        alert_id TEXT NOT NULL,
        channel_id TEXT,
        channel_kind TEXT NOT NULL,
        recipient TEXT,
        recipient_role TEXT,
        redacted INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 10,
        last_error TEXT,
        payload TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        next_attempt_at TEXT,
        sent_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS governance_delivery_alert ON governance_alert_deliveries(alert_id)",
    """
    CREATE TABLE IF NOT EXISTS governance_alert_claims (
        claim_key TEXT PRIMARY KEY,
        alert_id TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS governance_delivery_claims (
        delivery_id TEXT PRIMARY KEY,
        token TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
]


# Postgres REAL is float4, which rounds money to about seven digits. Widen the
# columns created by earlier releases. The text cast keeps the value as written
# (100.1 rather than 100.0999984741211). SQLite REAL is already float8.
_PG_WIDEN_REAL_COLUMNS = """
DO $$
DECLARE col record;
BEGIN
    FOR col IN
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name LIKE 'governance\\_%' AND data_type = 'real'
    LOOP
        EXECUTE format(
            'ALTER TABLE %I ALTER COLUMN %I TYPE DOUBLE PRECISION USING %I::text::double precision',
            col.table_name, col.column_name, col.column_name
        );
    END LOOP;
END $$
"""


_ENCRYPTED_SECRETS_KEY = "__og_encrypted_secrets__"
_SECRET_CHANNEL_KEYS = frozenset(
    {
        "webhook_url",
        "bot_token",
        "token",
        "password",
        "secret",
        "api_key",
        "apikey",
        "authorization",
        "smtp_password",
    }
)
_SECRET_CHANNEL_MARKERS = (
    "secret",
    "token",
    "password",
    "webhook",
    "api_key",
    "apikey",
    "credential",
)


def _is_secret_channel_key(key: str) -> bool:
    lowered = str(key).lower()
    if key in _SECRET_CHANNEL_KEYS or lowered in _SECRET_CHANNEL_KEYS:
        return True
    return any(marker in lowered for marker in _SECRET_CHANNEL_MARKERS)


def _alert_secret_wrapper() -> Any:
    from opengateway.config import get_settings
    from opengateway.credentials.crypto import DerivedKekWrapper, get_key_wrapper

    settings = get_settings()
    wrapper = get_key_wrapper(
        kek_file=settings.credential_kek_file,
        kms_key_id=settings.credential_kms_key_id,
        kms_region=settings.credential_kms_region,
    )
    if wrapper is not None:
        return wrapper
    return DerivedKekWrapper(settings.root_key, label="alert-channels")


def _protect_config_dict(
    channel_id: str,
    config: dict[str, Any],
    *,
    prefix: str = "",
    wrapper: Any | None = None,
) -> dict[str, Any]:
    from opengateway.credentials.crypto import encrypt_credential

    if _ENCRYPTED_SECRETS_KEY in config:
        return dict(config)
    plain: dict[str, Any] = {}
    secrets_out: dict[str, Any] = {}
    for key, value in config.items():
        key_text = str(key)
        path = f"{prefix}.{key_text}" if prefix else key_text
        if _is_secret_channel_key(key_text):
            if wrapper is None:
                wrapper = _alert_secret_wrapper()
            encoded = json.dumps(value, sort_keys=True)
            secrets_out[key_text] = encrypt_credential(
                wrapper,
                encoded,
                credential_name=f"alert-channel:{channel_id}:{path}",
            )
        elif isinstance(value, dict):
            plain[key_text] = _protect_config_dict(channel_id, value, prefix=path, wrapper=wrapper)
        else:
            plain[key_text] = value
    if secrets_out:
        plain[_ENCRYPTED_SECRETS_KEY] = {"v": 1, "items": secrets_out}
    return plain


def _protect_channel_config(channel_id: str, config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    if _ENCRYPTED_SECRETS_KEY in config:
        return dict(config)
    return _protect_config_dict(channel_id, config)


def _unprotect_config_dict(
    channel_id: str,
    config: Any,
    *,
    prefix: str = "",
    wrapper: Any | None = None,
) -> dict[str, Any]:
    from opengateway.credentials.crypto import CredentialCryptoError, decrypt_credential

    if not isinstance(config, dict):
        return {}
    result: dict[str, Any] = {}
    marker = config.get(_ENCRYPTED_SECRETS_KEY)
    for key, value in config.items():
        key_text = str(key)
        if key_text == _ENCRYPTED_SECRETS_KEY:
            continue
        path = f"{prefix}.{key_text}" if prefix else key_text
        if isinstance(value, dict):
            result[key_text] = _unprotect_config_dict(
                channel_id, value, prefix=path, wrapper=wrapper
            )
        else:
            result[key_text] = value
    if marker is None:
        return result
    if not isinstance(marker, dict) or not isinstance(marker.get("items"), dict):
        raise CredentialCryptoError("malformed encrypted alert channel secrets")
    if wrapper is None:
        wrapper = _alert_secret_wrapper()
    for key, envelope in marker["items"].items():
        if not isinstance(envelope, dict):
            raise CredentialCryptoError("malformed encrypted alert channel secret")
        path = f"{prefix}.{key}" if prefix else str(key)
        plaintext = decrypt_credential(
            wrapper,
            envelope,
            credential_name=f"alert-channel:{channel_id}:{path}",
        )
        try:
            result[str(key)] = json.loads(plaintext)
        except json.JSONDecodeError as exc:
            raise CredentialCryptoError("corrupt encrypted alert channel secret") from exc
    return result


def _unprotect_channel_config(channel_id: str, config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    return _unprotect_config_dict(channel_id, config)


def _decode_json(value: Any, fallback: Any) -> Any:
    if value is None or value == "":
        return fallback
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return fallback


def _encode_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _row_to_budget(row: Any) -> Budget:
    return Budget(
        id=str(row["id"]),
        scope=str(row["scope"]),
        target=str(row["target"]),
        window=str(row["window"]),
        limit_usd=float(row["limit_usd"]),
        on_limit=str(row["on_limit"]),
        unknown_price=str(row["unknown_price"]),
        thresholds=tuple(float(v) for v in _decode_json(row["thresholds"], [])),
        workspace_id=row["workspace_id"],
        org_id=row["org_id"],
        legacy=bool(row["legacy"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        metadata=_decode_json(row["metadata"], {}),
    )


def _row_to_spend(row: Any) -> SpendRecord:
    return SpendRecord(
        id=str(row["id"]),
        occurred_at=str(row["occurred_at"]),
        accepted_at=str(row["accepted_at"]),
        key_id=row["key_id"],
        person_id=row["person_id"],
        model=row["model"],
        workspace_id=row["workspace_id"],
        org_id=row["org_id"],
        groups=tuple(str(v) for v in _decode_json(row["groups"], [])),
        prompt_tokens=int(row["prompt_tokens"] or 0),
        completion_tokens=int(row["completion_tokens"] or 0),
        total_tokens=int(row["total_tokens"] or 0),
        cost_usd=float(row["cost_usd"] or 0.0),
        priced=bool(row["priced"]),
        request_id=row["request_id"],
        metadata=_decode_json(row["metadata"], {}),
    )


def _row_to_reservation(row: Any) -> BudgetReservation:
    return BudgetReservation(
        id=str(row["id"]),
        group_id=str(row["group_id"]),
        budget_id=str(row["budget_id"]),
        cost_usd=float(row["cost_usd"] or 0.0),
        accepted_at=str(row["accepted_at"]),
        expires_at=str(row["expires_at"]),
    )


def _spend_record_from_dict(payload: dict[str, Any]) -> SpendRecord:
    return SpendRecord(
        id=str(payload["id"]),
        occurred_at=str(payload["occurred_at"]),
        accepted_at=str(payload.get("accepted_at") or payload["occurred_at"]),
        key_id=payload.get("key_id"),
        person_id=payload.get("person_id"),
        model=payload.get("model"),
        workspace_id=payload.get("workspace_id"),
        org_id=payload.get("org_id"),
        groups=tuple(str(v) for v in (payload.get("groups") or [])),
        prompt_tokens=int(payload.get("prompt_tokens") or 0),
        completion_tokens=int(payload.get("completion_tokens") or 0),
        total_tokens=int(payload.get("total_tokens") or 0),
        cost_usd=float(payload.get("cost_usd") or 0.0),
        priced=bool(payload.get("priced", True)),
        request_id=payload.get("request_id"),
        metadata=dict(payload.get("metadata") or {}),
    )


def _spend_insert_sql() -> str:
    return """
        INSERT INTO governance_spend (
            id, occurred_at, accepted_at, key_id, person_id, model,
            workspace_id, org_id, groups, prompt_tokens, completion_tokens,
            total_tokens, cost_usd, priced, request_id, metadata
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO NOTHING
    """


def _spend_insert_params(record: SpendRecord) -> tuple[Any, ...]:
    return (
        record.id,
        record.occurred_at,
        record.accepted_at,
        record.key_id,
        record.person_id,
        record.model,
        record.workspace_id,
        record.org_id,
        _encode_json(list(record.groups)),
        record.prompt_tokens,
        record.completion_tokens,
        record.total_tokens,
        record.cost_usd,
        1 if record.priced else 0,
        record.request_id,
        _encode_json(record.metadata),
    )


def _row_to_alert(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "budget_id": str(row["budget_id"]),
        "scope": str(row["scope"]),
        "target": row["target"],
        "window": str(row["window"]),
        "period_key": str(row["period_key"]),
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "resets_at": row["resets_at"],
        "thresholds": [float(v) for v in _decode_json(row["thresholds"], [])],
        "threshold_percent": float(row["threshold_percent"]),
        "limit_usd": float(row["limit_usd"]),
        "spent_usd": float(row["spent_usd"]),
        "message": row["message"],
        "key_id": row["key_id"],
        "person_id": row["person_id"],
        "model": row["model"],
        "workspace_id": row["workspace_id"],
        "org_id": row["org_id"],
        "groups": [str(v) for v in _decode_json(row["groups"], [])],
        "created_at": str(row["created_at"]),
    }


def _row_to_channel(row: Any) -> dict[str, Any]:
    channel_id = str(row["id"])
    return {
        "id": channel_id,
        "name": str(row["name"]),
        "kind": str(row["kind"]),
        "config": _unprotect_channel_config(channel_id, _decode_json(row["config"], {})),
        "recipient_role": str(row["recipient_role"]),
        "workspace_id": row["workspace_id"],
        "org_id": row["org_id"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _row_to_delivery(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "alert_id": str(row["alert_id"]),
        "channel_id": row["channel_id"],
        "channel_kind": str(row["channel_kind"]),
        "recipient": row["recipient"],
        "recipient_role": row["recipient_role"],
        "redacted": bool(row["redacted"]),
        "status": str(row["status"]),
        "attempts": int(row["attempts"] or 0),
        "max_attempts": int(row["max_attempts"] or 10),
        "last_error": row["last_error"],
        "payload": _decode_json(row["payload"], {}),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "next_attempt_at": row["next_attempt_at"],
        "sent_at": row["sent_at"],
    }


class GovernanceStore(Protocol):
    def ensure_schema(self) -> None: ...
    def list_budgets(self) -> list[Budget]: ...
    def get_budget(self, budget_id: str) -> Budget | None: ...
    def save_budget(self, budget: Budget) -> None: ...
    def delete_budget(self, budget_id: str) -> bool: ...
    def insert_spend(
        self, record: SpendRecord, *, release_reservation_id: str | None = None
    ) -> None: ...
    def release_reservations(self, group_id: str) -> None: ...
    def list_reservations(
        self,
        *,
        group_id: str | None = None,
        budget_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[BudgetReservation]: ...
    def reservation_transaction(
        self,
        *,
        since: str,
        until: str | None,
        now_iso: str,
        group_id: str,
        accepted_at: str,
        expires_at: str,
        budget_ids: list[str],
        check: Callable[
            [list[SpendRecord], list[BudgetReservation]],
            tuple[Any, list[tuple[str, float]]],
        ],
    ) -> Any: ...
    def list_spend(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        key_id: str | None = None,
        person_id: str | None = None,
        model: str | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        limit: int | None = None,
    ) -> list[SpendRecord]: ...
    def reprice_spend(
        self, model: str, input_price_per_1k: float, output_price_per_1k: float
    ) -> int: ...
    def insert_alert(self, alert: dict[str, Any]) -> bool: ...
    def list_alerts(
        self,
        *,
        budget_id: str | None = None,
        period_key: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...
    def get_alert(self, alert_id: str) -> dict[str, Any] | None: ...
    def delete_alerts_before(self, cutoff_iso: str) -> int: ...
    def list_read_ids(self, actor_id: str) -> set[str]: ...
    def mark_alert_read(self, alert_id: str, actor_id: str, read_at: str) -> None: ...
    def save_channel(self, channel: dict[str, Any]) -> None: ...
    def list_channels(self) -> list[dict[str, Any]]: ...
    def get_channel(self, channel_id: str) -> dict[str, Any] | None: ...
    def delete_channel(self, channel_id: str) -> bool: ...
    def save_delivery(self, delivery: dict[str, Any]) -> None: ...
    def list_deliveries(
        self,
        *,
        alert_id: str | None = None,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...
    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None: ...
    def delete_deliveries_before(self, cutoff_iso: str) -> int: ...
    def claim_alert(self, claim_key: str, alert_id: str, created_at: str) -> bool: ...
    def claim_delivery(
        self, delivery_id: str, token: str, now_iso: str, expires_at: str
    ) -> bool: ...
    def release_delivery_claim(self, delivery_id: str, token: str) -> None: ...


def _translate_placeholders(sql: str) -> str:
    counter = 0

    def replace(_match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return f"${counter}"

    return re.sub(r"\?", replace, sql)


def _run_coroutine(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coro).result()


class _SQLGovernanceStore:
    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        raise NotImplementedError

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        raise NotImplementedError

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
        raise NotImplementedError

    def ensure_schema(self) -> None:
        for statement in _SCHEMA_STATEMENTS:
            self._execute(statement)

    def list_budgets(self) -> list[Budget]:
        rows = self._fetchall("SELECT * FROM governance_budgets ORDER BY created_at, id")
        return [_row_to_budget(row) for row in rows]

    def get_budget(self, budget_id: str) -> Budget | None:
        row = self._fetchone("SELECT * FROM governance_budgets WHERE id = ?", (budget_id,))
        return _row_to_budget(row) if row is not None else None

    def save_budget(self, budget: Budget) -> None:
        self._execute(
            """
            INSERT INTO governance_budgets (
                id, scope, target, "window", limit_usd, on_limit, unknown_price,
                thresholds, workspace_id, org_id, legacy, created_at, updated_at, metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                scope = excluded.scope,
                target = excluded.target,
                "window" = excluded."window",
                limit_usd = excluded.limit_usd,
                on_limit = excluded.on_limit,
                unknown_price = excluded.unknown_price,
                thresholds = excluded.thresholds,
                workspace_id = excluded.workspace_id,
                org_id = excluded.org_id,
                legacy = excluded.legacy,
                updated_at = excluded.updated_at,
                metadata = excluded.metadata
            """,
            (
                budget.id,
                budget.scope,
                budget.target,
                budget.window,
                budget.limit_usd,
                budget.on_limit,
                budget.unknown_price,
                _encode_json(list(budget.thresholds)),
                budget.workspace_id,
                budget.org_id,
                1 if budget.legacy else 0,
                budget.created_at,
                budget.updated_at,
                _encode_json(budget.metadata),
            ),
        )

    def delete_budget(self, budget_id: str) -> bool:
        row = self._fetchone("SELECT id FROM governance_budgets WHERE id = ?", (budget_id,))
        if row is None:
            return False
        self._execute("DELETE FROM governance_budgets WHERE id = ?", (budget_id,))
        return True

    def insert_spend(
        self, record: SpendRecord, *, release_reservation_id: str | None = None
    ) -> None:
        self._execute(_spend_insert_sql(), _spend_insert_params(record))
        if release_reservation_id:
            self.release_reservations(release_reservation_id)

    def release_reservations(self, group_id: str) -> None:
        self._execute(
            "DELETE FROM governance_reservations WHERE group_id = ?",
            (group_id,),
        )

    def list_reservations(
        self,
        *,
        group_id: str | None = None,
        budget_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[BudgetReservation]:
        clauses: list[str] = []
        params: list[Any] = []
        if group_id is not None:
            clauses.append("group_id = ?")
            params.append(group_id)
        if budget_id is not None:
            clauses.append("budget_id = ?")
            params.append(budget_id)
        if since is not None:
            clauses.append("accepted_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("accepted_at < ?")
            params.append(until)
        sql = "SELECT * FROM governance_reservations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY accepted_at, id"
        return [_row_to_reservation(row) for row in self._fetchall(sql, tuple(params))]

    def reservation_transaction(
        self,
        *,
        since: str,
        until: str | None,
        now_iso: str,
        group_id: str,
        accepted_at: str,
        expires_at: str,
        budget_ids: list[str],
        check: Callable[
            [list[SpendRecord], list[BudgetReservation]],
            tuple[Any, list[tuple[str, float]]],
        ],
    ) -> Any:
        raise NotImplementedError

    def list_spend(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        key_id: str | None = None,
        person_id: str | None = None,
        model: str | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        limit: int | None = None,
    ) -> list[SpendRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("occurred_at < ?")
            params.append(until)
        for column, value in (
            ("key_id", key_id),
            ("person_id", person_id),
            ("model", model),
            ("workspace_id", workspace_id),
            ("org_id", org_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM governance_spend"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY occurred_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_to_spend(row) for row in self._fetchall(sql, tuple(params))]

    def reprice_spend(
        self, model: str, input_price_per_1k: float, output_price_per_1k: float
    ) -> int:
        rows = self._fetchall(
            "SELECT * FROM governance_spend WHERE model = ? AND priced = 0", (model,)
        )
        updated = 0
        for row in rows:
            prompt = int(row["prompt_tokens"] or 0)
            completion = int(row["completion_tokens"] or 0)
            total = int(row["total_tokens"] or 0)
            if completion == 0 and total > prompt:
                completion = total - prompt
            if prompt == 0 and completion == 0 and total > 0:
                completion = total
            cost = (prompt / 1000.0) * input_price_per_1k + (
                completion / 1000.0
            ) * output_price_per_1k
            self._execute(
                "UPDATE governance_spend SET cost_usd = ?, priced = 1 WHERE id = ?",
                (cost, row["id"]),
            )
            updated += 1
        return updated

    def insert_alert(self, alert: dict[str, Any]) -> bool:
        inserted = self._execute(
            """
            INSERT INTO governance_alerts (
                id, budget_id, scope, target, "window", period_key, window_start,
                window_end, resets_at, thresholds, threshold_percent, limit_usd,
                spent_usd, message, key_id, person_id, model, workspace_id,
                org_id, groups, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO NOTHING
            """,
            (
                alert["id"],
                alert["budget_id"],
                alert["scope"],
                alert.get("target"),
                alert["window"],
                alert["period_key"],
                alert.get("window_start"),
                alert.get("window_end"),
                alert.get("resets_at"),
                _encode_json(alert.get("thresholds", [])),
                float(alert["threshold_percent"]),
                float(alert["limit_usd"]),
                float(alert["spent_usd"]),
                alert.get("message"),
                alert.get("key_id"),
                alert.get("person_id"),
                alert.get("model"),
                alert.get("workspace_id"),
                alert.get("org_id"),
                _encode_json(alert.get("groups", [])),
                alert["created_at"],
            ),
        )
        return inserted > 0

    def claim_alert(self, claim_key: str, alert_id: str, created_at: str) -> bool:
        inserted = self._execute(
            """
            INSERT INTO governance_alert_claims (claim_key, alert_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(claim_key) DO NOTHING
            """,
            (claim_key, alert_id, created_at),
        )
        return inserted > 0

    def claim_delivery(self, delivery_id: str, token: str, now_iso: str, expires_at: str) -> bool:
        claimed = self._execute(
            """
            INSERT INTO governance_delivery_claims (delivery_id, token, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(delivery_id) DO UPDATE SET
                token = excluded.token,
                expires_at = excluded.expires_at
            WHERE governance_delivery_claims.expires_at <= ?
            """,
            (delivery_id, token, expires_at, now_iso),
        )
        return claimed > 0

    def release_delivery_claim(self, delivery_id: str, token: str) -> None:
        self._execute(
            "DELETE FROM governance_delivery_claims WHERE delivery_id = ? AND token = ?",
            (delivery_id, token),
        )

    def list_alerts(
        self,
        *,
        budget_id: str | None = None,
        period_key: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if budget_id is not None:
            clauses.append("budget_id = ?")
            params.append(budget_id)
        if period_key is not None:
            clauses.append("period_key = ?")
            params.append(period_key)
        sql = "SELECT * FROM governance_alerts"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_to_alert(row) for row in self._fetchall(sql, tuple(params))]

    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM governance_alerts WHERE id = ?", (alert_id,))
        return _row_to_alert(row) if row is not None else None

    def delete_alerts_before(self, cutoff_iso: str) -> int:
        rows = self._fetchall(
            "SELECT id FROM governance_alerts WHERE created_at < ?", (cutoff_iso,)
        )
        ids = [row["id"] for row in rows]
        if not ids:
            return 0
        for alert_id in ids:
            self._execute("DELETE FROM governance_alert_reads WHERE alert_id = ?", (alert_id,))
            self._execute("DELETE FROM governance_alert_deliveries WHERE alert_id = ?", (alert_id,))
            self._execute("DELETE FROM governance_alerts WHERE id = ?", (alert_id,))
        return len(ids)

    def list_read_ids(self, actor_id: str) -> set[str]:
        rows = self._fetchall(
            "SELECT alert_id FROM governance_alert_reads WHERE actor_id = ?", (actor_id,)
        )
        return {str(row["alert_id"]) for row in rows}

    def mark_alert_read(self, alert_id: str, actor_id: str, read_at: str) -> None:
        self._execute(
            """
            INSERT INTO governance_alert_reads (alert_id, actor_id, read_at)
            VALUES (?, ?, ?)
            ON CONFLICT(alert_id, actor_id) DO UPDATE SET read_at = excluded.read_at
            """,
            (alert_id, actor_id, read_at),
        )

    def save_channel(self, channel: dict[str, Any]) -> None:
        self._execute(
            """
            INSERT INTO governance_alert_channels (
                id, name, kind, config, recipient_role, workspace_id, org_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                kind = excluded.kind,
                config = excluded.config,
                recipient_role = excluded.recipient_role,
                workspace_id = excluded.workspace_id,
                org_id = excluded.org_id,
                updated_at = excluded.updated_at
            """,
            (
                channel["id"],
                channel["name"],
                channel["kind"],
                _encode_json(
                    _protect_channel_config(str(channel["id"]), dict(channel.get("config") or {}))
                ),
                channel.get("recipient_role", "admin"),
                channel.get("workspace_id"),
                channel.get("org_id"),
                channel["created_at"],
                channel["updated_at"],
            ),
        )

    def list_channels(self) -> list[dict[str, Any]]:
        rows = self._fetchall("SELECT * FROM governance_alert_channels ORDER BY created_at, id")
        return [_row_to_channel(row) for row in rows]

    def get_channel(self, channel_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM governance_alert_channels WHERE id = ?", (channel_id,))
        return _row_to_channel(row) if row is not None else None

    def delete_channel(self, channel_id: str) -> bool:
        row = self._fetchone("SELECT id FROM governance_alert_channels WHERE id = ?", (channel_id,))
        if row is None:
            return False
        self._execute("DELETE FROM governance_alert_channels WHERE id = ?", (channel_id,))
        return True

    def save_delivery(self, delivery: dict[str, Any]) -> None:
        self._execute(
            """
            INSERT INTO governance_alert_deliveries (
                id, alert_id, channel_id, channel_kind, recipient,
                recipient_role, redacted, status, attempts, max_attempts,
                last_error, payload, created_at, updated_at, next_attempt_at, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                attempts = excluded.attempts,
                max_attempts = excluded.max_attempts,
                last_error = excluded.last_error,
                payload = excluded.payload,
                updated_at = excluded.updated_at,
                next_attempt_at = excluded.next_attempt_at,
                sent_at = excluded.sent_at
            """,
            (
                delivery["id"],
                delivery["alert_id"],
                delivery.get("channel_id"),
                delivery["channel_kind"],
                delivery.get("recipient"),
                delivery.get("recipient_role"),
                1 if delivery.get("redacted") else 0,
                delivery["status"],
                int(delivery.get("attempts", 0)),
                int(delivery.get("max_attempts", 10)),
                delivery.get("last_error"),
                _encode_json(delivery.get("payload", {})),
                delivery["created_at"],
                delivery["updated_at"],
                delivery.get("next_attempt_at"),
                delivery.get("sent_at"),
            ),
        )

    def list_deliveries(
        self,
        *,
        alert_id: str | None = None,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if alert_id is not None:
            clauses.append("alert_id = ?")
            params.append(alert_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        sql = "SELECT * FROM governance_alert_deliveries"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_to_delivery(row) for row in self._fetchall(sql, tuple(params))]

    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            "SELECT * FROM governance_alert_deliveries WHERE id = ?", (delivery_id,)
        )
        return _row_to_delivery(row) if row is not None else None

    def delete_deliveries_before(self, cutoff_iso: str) -> int:
        rows = self._fetchall(
            "SELECT id FROM governance_alert_deliveries WHERE created_at < ?", (cutoff_iso,)
        )
        for row in rows:
            self._execute("DELETE FROM governance_alert_deliveries WHERE id = ?", (row["id"],))
        return len(rows)


class SQLiteGovernanceStore(_SQLGovernanceStore):
    def __init__(self, path: str) -> None:
        self._lock = threading.RLock()
        self._path = path
        if path != ":memory:":
            from opengateway.storage_permissions import prepare_private_sqlite_path

            prepare_private_sqlite_path(path)
        self._conn = sqlite3.connect(
            path,
            check_same_thread=False,
            timeout=10.0,
            isolation_level=None,
        )
        if path != ":memory:":
            with contextlib.suppress(OSError):
                os.chmod(os.path.abspath(path), 0o600)
        self._conn.row_factory = sqlite3.Row
        self.ensure_schema()
        if path != ":memory:":
            secure_sqlite_connection(path)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            return int(cursor.rowcount or 0)

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def insert_spend(
        self, record: SpendRecord, *, release_reservation_id: str | None = None
    ) -> None:
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(_spend_insert_sql(), _spend_insert_params(record))
                if release_reservation_id:
                    conn.execute(
                        "DELETE FROM governance_reservations WHERE group_id = ?",
                        (release_reservation_id,),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def reservation_transaction(
        self,
        *,
        since: str,
        until: str | None,
        now_iso: str,
        group_id: str,
        accepted_at: str,
        expires_at: str,
        budget_ids: list[str],
        check: Callable[
            [list[SpendRecord], list[BudgetReservation]],
            tuple[Any, list[tuple[str, float]]],
        ],
    ) -> Any:
        spend_sql = "SELECT * FROM governance_spend WHERE occurred_at >= ?"
        spend_params: list[Any] = [since]
        if until is not None:
            spend_sql += " AND occurred_at < ?"
            spend_params.append(until)
        spend_sql += " ORDER BY occurred_at DESC"
        resv_sql = "SELECT * FROM governance_reservations WHERE expires_at > ? AND accepted_at >= ?"
        resv_params: list[Any] = [now_iso, since]
        if until is not None:
            resv_sql += " AND accepted_at < ?"
            resv_params.append(until)
        resv_sql += " ORDER BY accepted_at, id"
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM governance_reservations WHERE expires_at <= ?",
                    (now_iso,),
                )
                spend_rows = [
                    _row_to_spend(row)
                    for row in conn.execute(spend_sql, tuple(spend_params)).fetchall()
                ]
                reservation_rows = [
                    _row_to_reservation(row)
                    for row in conn.execute(resv_sql, tuple(resv_params)).fetchall()
                ]
                result, inserts = check(spend_rows, reservation_rows)
                for budget_id, cost_usd in inserts:
                    conn.execute(
                        """
                        INSERT INTO governance_reservations (
                            id, group_id, budget_id, cost_usd, accepted_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"resv_{secrets.token_hex(10)}",
                            group_id,
                            budget_id,
                            float(cost_usd),
                            accepted_at,
                            expires_at,
                        ),
                    )
                conn.execute("COMMIT")
                return result
            except BaseException:
                conn.execute("ROLLBACK")
                raise


class PostgresGovernanceStore(_SQLGovernanceStore):
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def _ensure_ready(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return

            async def init_schema() -> None:
                import asyncpg

                conn = await asyncpg.connect(self._database_url)
                try:
                    for statement in _SCHEMA_STATEMENTS:
                        await conn.execute(statement)
                    await conn.execute(_PG_WIDEN_REAL_COLUMNS)
                finally:
                    await conn.close()

            _run_coroutine(init_schema())
            self._schema_ready = True

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self._ensure_ready()
        translated = _translate_placeholders(sql)

        async def execute() -> int:
            import asyncpg

            conn = await asyncpg.connect(self._database_url)
            try:
                result = await conn.execute(translated, *params)
            finally:
                await conn.close()
            match = re.search(r"(\d+)$", str(result))
            return int(match.group(1)) if match else 0

        return int(_run_coroutine(execute()))

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        self._ensure_ready()
        translated = _translate_placeholders(sql)

        async def fetch() -> list[Any]:
            import asyncpg

            conn = await asyncpg.connect(self._database_url)
            try:
                return list(await conn.fetch(translated, *params))
            finally:
                await conn.close()

        return list(_run_coroutine(fetch()))

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
        self._ensure_ready()
        translated = _translate_placeholders(sql)

        async def fetch() -> Any | None:
            import asyncpg

            conn = await asyncpg.connect(self._database_url)
            try:
                return await conn.fetchrow(translated, *params)
            finally:
                await conn.close()

        return _run_coroutine(fetch())

    def insert_spend(
        self, record: SpendRecord, *, release_reservation_id: str | None = None
    ) -> None:
        self._ensure_ready()
        insert_sql = _translate_placeholders(_spend_insert_sql())
        insert_params = _spend_insert_params(record)
        delete_sql = _translate_placeholders(
            "DELETE FROM governance_reservations WHERE group_id = ?"
        )

        async def txn() -> None:
            import asyncpg

            conn = await asyncpg.connect(self._database_url)
            try:
                async with conn.transaction():
                    await conn.execute(insert_sql, *insert_params)
                    if release_reservation_id:
                        await conn.execute(delete_sql, release_reservation_id)
            finally:
                await conn.close()

        _run_coroutine(txn())

    def reservation_transaction(
        self,
        *,
        since: str,
        until: str | None,
        now_iso: str,
        group_id: str,
        accepted_at: str,
        expires_at: str,
        budget_ids: list[str],
        check: Callable[
            [list[SpendRecord], list[BudgetReservation]],
            tuple[Any, list[tuple[str, float]]],
        ],
    ) -> Any:
        self._ensure_ready()
        spend_sql = "SELECT * FROM governance_spend WHERE occurred_at >= ?"
        spend_params: list[Any] = [since]
        if until is not None:
            spend_sql += " AND occurred_at < ?"
            spend_params.append(until)
        spend_sql += " ORDER BY occurred_at DESC"
        resv_sql = "SELECT * FROM governance_reservations WHERE expires_at > ? AND accepted_at >= ?"
        resv_params: list[Any] = [now_iso, since]
        if until is not None:
            resv_sql += " AND accepted_at < ?"
            resv_params.append(until)
        resv_sql += " ORDER BY accepted_at, id"
        translated_spend = _translate_placeholders(spend_sql)
        translated_resv = _translate_placeholders(resv_sql)
        delete_expired = _translate_placeholders(
            "DELETE FROM governance_reservations WHERE expires_at <= ?"
        )
        insert_sql = _translate_placeholders(
            """
            INSERT INTO governance_reservations (
                id, group_id, budget_id, cost_usd, accepted_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """
        )

        async def txn() -> Any:
            import asyncpg

            conn = await asyncpg.connect(self._database_url)
            try:
                async with conn.transaction():
                    for budget_id in sorted(set(budget_ids)):
                        await conn.execute(
                            "SELECT pg_advisory_xact_lock(hashtext($1)::bigint)",
                            budget_id,
                        )
                    await conn.execute(delete_expired, now_iso)
                    spend_rows = [
                        _row_to_spend(row)
                        for row in await conn.fetch(translated_spend, *spend_params)
                    ]
                    reservation_rows = [
                        _row_to_reservation(row)
                        for row in await conn.fetch(translated_resv, *resv_params)
                    ]
                    result, inserts = check(spend_rows, reservation_rows)
                    for budget_id, cost_usd in inserts:
                        await conn.execute(
                            insert_sql,
                            f"resv_{secrets.token_hex(10)}",
                            group_id,
                            budget_id,
                            float(cost_usd),
                            accepted_at,
                            expires_at,
                        )
                return result
            finally:
                await conn.close()

        return _run_coroutine(txn())


_store_lock = threading.Lock()
_store: GovernanceStore | None = None
_store_key: tuple[Any, ...] | None = None


def _store_key_for(settings: Settings) -> tuple[Any, ...]:
    choice = settings.budget_store.strip().lower()
    if choice in {"sqlite", "embedded", "local"}:
        kind = "sqlite"
    elif choice in {"postgres", "postgresql"}:
        kind = "postgres"
    else:
        kind = "postgres" if settings.database_url_str else "sqlite"
    if kind == "postgres":
        return ("postgres", settings.database_url_str)
    return ("sqlite", os.path.abspath(settings.budget_db_path))


def get_store(settings: Settings | None = None) -> GovernanceStore:
    global _store, _store_key
    settings = settings or get_settings()
    key = _store_key_for(settings)
    with _store_lock:
        if _store is not None and _store_key == key:
            return _store
        if isinstance(_store, SQLiteGovernanceStore):
            _store.close()
        if key[0] == "postgres":
            if not settings.database_url_str:
                raise RuntimeError("postgres budget store requires DATABASE_URL")
            _store = PostgresGovernanceStore(str(settings.database_url_str))
        else:
            _store = SQLiteGovernanceStore(str(settings.budget_db_path))
        _store_key = key
        return _store


def reset_store_cache() -> None:
    global _store, _store_key, _ledger_last_error
    with _store_lock:
        if isinstance(_store, SQLiteGovernanceStore):
            _store.close()
        _store = None
        _store_key = None
    _ledger_last_error = None


# ── Budget CRUD ─────────────────────────────────────────────────────────────


def list_budgets(store: GovernanceStore | None = None) -> list[Budget]:
    return (store or get_store()).list_budgets()


def get_budget(budget_id: str, store: GovernanceStore | None = None) -> Budget | None:
    return (store or get_store()).get_budget(budget_id)


def create_budget(
    *,
    scope: str,
    limit_usd: float,
    target: str | None = None,
    window: str = "total",
    on_limit: str = "refuse",
    unknown_price: str | None = None,
    thresholds: list[float] | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    budget_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    validate: bool = True,
) -> Budget:
    target_store = store or get_store()
    timestamp = _iso_z(now or now_utc())
    if validate:
        effective_thresholds = (
            thresholds if thresholds is not None else list(get_settings().alert_thresholds)
        )
        (
            norm_scope,
            norm_target,
            norm_window,
            limit,
            norm_mode,
            norm_unknown,
            norm_thresholds,
            norm_ws,
            norm_org,
        ) = _validate_budget_fields(
            scope=scope,
            target=target,
            window=window,
            limit_usd=limit_usd,
            on_limit=on_limit,
            unknown_price=unknown_price,
            thresholds=effective_thresholds,
            workspace_id=workspace_id,
            org_id=org_id,
        )
    else:
        norm_scope = normalize_scope(scope)
        norm_target = target or "*"
        norm_window = window
        limit = float(limit_usd)
        norm_mode = on_limit
        norm_unknown = _normalize_unknown_price(unknown_price)
        norm_thresholds = tuple(thresholds or ())
        norm_ws = workspace_id
        norm_org = org_id
    record = Budget(
        id=budget_id or f"bgt_{secrets.token_hex(8)}",
        scope=norm_scope,
        target=norm_target,
        window=norm_window,
        limit_usd=limit,
        on_limit=norm_mode,
        unknown_price=norm_unknown,
        thresholds=norm_thresholds,
        workspace_id=norm_ws,
        org_id=norm_org,
        created_at=timestamp,
        updated_at=timestamp,
        metadata=metadata or {},
    )
    target_store.save_budget(record)
    return record


def update_budget(
    budget_id: str,
    *,
    limit_usd: float | None = None,
    on_limit: str | None = None,
    unknown_price: str | None = None,
    thresholds: list[float] | None = None,
    window: str | None = None,
    target: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> Budget:
    target_store = store or get_store()
    existing = target_store.get_budget(budget_id)
    if existing is None:
        raise InvalidRequestError(f"budget not found: {budget_id}")
    new_limit = existing.limit_usd if limit_usd is None else float(limit_usd)
    if new_limit <= 0:
        raise InvalidRequestError("limit_usd must be greater than zero")
    new_mode = existing.on_limit if on_limit is None else str(on_limit).strip().lower()
    if new_mode not in MODES:
        raise InvalidRequestError(f"invalid budget mode: {new_mode}")
    new_unknown = (
        existing.unknown_price if unknown_price is None else _normalize_unknown_price(unknown_price)
    )
    new_window = existing.window if window is None else str(window).strip().lower()
    if new_window not in WINDOWS:
        raise InvalidRequestError(f"invalid budget window: {new_window}")
    new_thresholds = (
        existing.thresholds if thresholds is None else _normalize_thresholds(thresholds)
    )
    updated = Budget(
        id=existing.id,
        scope=existing.scope,
        target=existing.target if target is None else (target or "*"),
        window=new_window,
        limit_usd=new_limit,
        on_limit=new_mode,
        unknown_price=new_unknown,
        thresholds=new_thresholds,
        workspace_id=existing.workspace_id if workspace_id is None else workspace_id,
        org_id=existing.org_id if org_id is None else org_id,
        legacy=existing.legacy,
        created_at=existing.created_at,
        updated_at=_iso_z(now or now_utc()),
        metadata=existing.metadata,
    )
    target_store.save_budget(updated)
    return updated


def delete_budget(budget_id: str, store: GovernanceStore | None = None) -> bool:
    return (store or get_store()).delete_budget(budget_id)


# ── Pricing helpers ─────────────────────────────────────────────────────────


def price_info_for(
    model: str,
    route: Any = None,
    resolved: Any = None,
    used_module: str | None = None,
) -> PriceInfo:
    """Return pricing for ``model``, preferring the actual provider and then
    the cheapest eligible offer (ADR-008 worst-case prechecks)."""
    candidates: list[tuple[float, float, str | None]] = []
    offers = getattr(resolved, "offers", None) or ()
    for offer in offers:
        input_price = getattr(offer, "input_price_per_1k", None)
        output_price = getattr(offer, "output_price_per_1k", None)
        if input_price is None or output_price is None:
            continue
        if float(input_price) <= 0 and float(output_price) <= 0:
            continue
        candidates.append(
            (
                float(input_price),
                float(output_price),
                getattr(offer, "module", None),
            )
        )
    if route is not None:
        input_price = float(getattr(route, "input_price_per_1k", 0.0) or 0.0)
        output_price = float(getattr(route, "output_price_per_1k", 0.0) or 0.0)
        if input_price > 0 or output_price > 0:
            candidates.append((input_price, output_price, None))
    if not candidates:
        # Catalogue fallback: a known entry with explicit prices.
        try:
            from opengateway.catalogue import get_catalogue

            entry = get_catalogue().find(model)
        except Exception:
            entry = None
        if entry is not None:
            for offer_route in entry.routes.values():
                for offer in offer_route.providers:
                    if offer.input_price_per_1k is None or offer.output_price_per_1k is None:
                        continue
                    if offer.input_price_per_1k <= 0 and offer.output_price_per_1k <= 0:
                        continue
                    candidates.append(
                        (
                            float(offer.input_price_per_1k),
                            float(offer.output_price_per_1k),
                            offer.module,
                        )
                    )
                if offer_route.input_price_per_1k is not None:
                    ip = float(offer_route.input_price_per_1k or 0.0)
                    op = float(offer_route.output_price_per_1k or 0.0)
                    if ip > 0 or op > 0:
                        candidates.append((ip, op, None))
        if not candidates and route is not None:
            # A legacy route with explicit zero pricing is treated as known
            # for legacy compatibility, but unknown for new budgets.
            return PriceInfo(0.0, 0.0, False)
    if not candidates:
        return PriceInfo(0.0, 0.0, False)
    if used_module is not None:
        for candidate in candidates:
            if candidate[2] == used_module:
                return PriceInfo(candidate[0], candidate[1], True)
        if route is not None:
            input_price = float(getattr(route, "input_price_per_1k", 0.0) or 0.0)
            output_price = float(getattr(route, "output_price_per_1k", 0.0) or 0.0)
            if input_price > 0 or output_price > 0:
                return PriceInfo(input_price, output_price, True)
    chosen = min(candidates, key=lambda item: (item[0] + item[1], item[2] or ""))
    return PriceInfo(chosen[0], chosen[1], True)


def worst_case_cost_usd(
    body: dict[str, Any],
    price: PriceInfo,
    *,
    max_output_tokens: int | None = None,
) -> float:
    payload = {
        key: body.get(key)
        for key in ("messages", "system", "tools", "functions")
        if body.get(key) is not None
    }
    try:
        prompt_chars = len(json.dumps(payload, separators=(",", ":"), default=str))
    except (TypeError, ValueError):
        prompt_chars = 0
    prompt_tokens = max(1, prompt_chars // 4)
    max_completion = body.get("max_tokens")
    if max_completion is None:
        max_completion = body.get("max_completion_tokens")
    if max_completion is None:
        max_completion = body.get("max_output_tokens")
    if max_completion is None:
        max_completion = max_output_tokens
    if max_completion is None:
        max_completion = 4096
    try:
        completion_tokens = int(max_completion)
    except (TypeError, ValueError):
        completion_tokens = 4096
    return (prompt_tokens / 1000.0) * price.input_per_1k + (
        max(0, completion_tokens) / 1000.0
    ) * price.output_per_1k


def settle_cost_usd(usage: dict[str, Any], price: PriceInfo) -> tuple[int, int, int, float, bool]:
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    if total == 0:
        total = prompt + completion
    if completion == 0 and total > prompt:
        completion = total - prompt
    if prompt == 0 and completion == 0 and total > 0:
        completion = total
    if not price.known:
        return prompt, completion, total, 0.0, False
    cost = (prompt / 1000.0) * price.input_per_1k + (completion / 1000.0) * price.output_per_1k
    return prompt, completion, total, cost, True


# ── Spend computation and evaluation ────────────────────────────────────────


def _legacy_cost_budget(ctx: LimitContext, now: datetime) -> Budget | None:
    if ctx.max_cost_usd is None:
        return None
    timestamp = _iso_z(_EPOCH)
    return Budget(
        id=f"legacy-cost:{ctx.key_id}",
        scope="key",
        target=ctx.key_id,
        window="total",
        limit_usd=float(ctx.max_cost_usd),
        on_limit="refuse",
        unknown_price="allow",
        legacy=True,
        created_at=timestamp,
        updated_at=timestamp,
        metadata={"legacy_column": "max_cost_usd", "now": _iso_z(now)},
    )


def compute_status(
    budget: Budget,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    rows: list[SpendRecord] | None = None,
) -> BudgetStatus:
    target_store = store or get_store()
    moment = (now or now_utc()).astimezone(UTC)
    start, end, period_key, resets_at = utc_window(budget.window, moment, budget.created_at)
    since = _iso_z(start)
    until = _iso_z(end) if end is not None else None
    spend_rows = rows if rows is not None else target_store.list_spend(since=since, until=until)
    spent = 0.0
    for row in spend_rows:
        if until is not None and row.occurred_at >= until:
            continue
        if row.occurred_at < since:
            continue
        if budget_matches_spend(budget, row):
            spent += row.cost_usd
    spent = round(spent, 10)
    remaining = round(float(budget.limit_usd) - spent, 10)
    return BudgetStatus(
        budget=budget,
        spent_usd=spent,
        limit_usd=float(budget.limit_usd),
        remaining_usd=remaining,
        resets_at=resets_at,
        period_key=period_key,
        window_start=since,
        window_end=until,
        visible=budget.visible,
    )


def _success_headers(statuses: list[BudgetStatus]) -> dict[str, str]:
    visible = [
        status
        for status in statuses
        if status.visible
        and status.budget.on_limit == "refuse"
        and status.budget.scope in VISIBLE_SCOPES
    ]
    if not visible:
        return {}
    tightest = min(visible, key=lambda status: status.tightness)
    return {
        "x-og-budget-remaining-usd": f"{max(0.0, tightest.remaining_usd):.6f}",
        "x-og-budget-limit-usd": f"{tightest.limit_usd:.6f}",
        "x-og-budget-scope": tightest.budget.scope,
        "x-og-budget-window": tightest.budget.window,
        "x-og-budget-reset": tightest.resets_at or "never",
    }


def _status_from_rows(
    budget: Budget,
    rows: list[SpendRecord],
    *,
    now: datetime,
) -> tuple[BudgetStatus, str, str | None]:
    start, end, period_key, resets_at = utc_window(budget.window, now, budget.created_at)
    since = _iso_z(start)
    until = _iso_z(end) if end is not None else None
    spent = 0.0
    for row in rows:
        if until is not None and row.occurred_at >= until:
            continue
        if row.occurred_at < since:
            continue
        if budget_matches_spend(budget, row):
            spent += row.cost_usd
    spent = round(spent, 10)
    return (
        BudgetStatus(
            budget=budget,
            spent_usd=spent,
            limit_usd=float(budget.limit_usd),
            remaining_usd=round(float(budget.limit_usd) - spent, 10),
            resets_at=resets_at,
            period_key=period_key,
            window_start=since,
            window_end=until,
            visible=budget.visible,
        ),
        since,
        until,
    )


def evaluate_request(
    ctx: LimitContext,
    model: str,
    body: dict[str, Any],
    *,
    route: Any = None,
    resolved: Any = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> EvaluationResult:
    """Check all applicable refusing budgets before provider dispatch.

    Raises ``BudgetExceededError``, ``PriceUnavailableError`` or
    ``LimitsUnavailableError`` on refusal. Worst-case estimates apply to
    every refusing scope (hidden-scope refusals never disclose amounts) and
    are atomically reserved in the shared ledger for concurrent/multi-replica
    safety. Returns headers for the tightest visible key/person budget.
    """
    try:
        target_store = store or get_store()
        all_budgets = target_store.list_budgets()
    except Exception as exc:
        logger.error("budget store unavailable during pre-dispatch check", exc_info=True)
        raise LimitsUnavailableError("budget store unavailable") from exc
    moment = (now or now_utc()).astimezone(UTC)
    matching: list[Budget] = [
        budget for budget in all_budgets if not budget.legacy and budget_applies(budget, ctx, model)
    ]
    legacy = _legacy_cost_budget(ctx, moment)
    if legacy is not None:
        matching.append(legacy)
    if not matching:
        return EvaluationResult(statuses=(), headers={}, has_budget=False)

    refusing_budgets = [budget for budget in matching if budget.on_limit == "refuse"]
    price = PriceInfo(0.0, 0.0, False)
    if refusing_budgets:
        primary_module: str | None = None
        targets = getattr(resolved, "targets", None) if resolved is not None else None
        if targets:
            primary_module = getattr(targets[0], "module", None)
        price = price_info_for(model, route=route, resolved=resolved, used_module=primary_module)
        unknown_denied = any(
            budget.unknown_price != "allow" and not budget.legacy for budget in refusing_budgets
        )
        if unknown_denied and not price.known:
            raise PriceUnavailableError(f"price unavailable for model: {model}")

    windows: dict[str, tuple[str, str | None]] = {}
    for budget in matching:
        start, end, _period_key, _resets = utc_window(budget.window, moment, budget.created_at)
        windows[budget.id] = (_iso_z(start), _iso_z(end) if end is not None else None)
    since = min(item[0] for item in windows.values())
    until_values = [item[1] for item in windows.values()]
    until: str | None = (
        None
        if any(item is None for item in until_values)
        else max(str(item) for item in until_values if item is not None)
    )
    now_text = _iso_z(moment)
    accepted_at = now_text
    settings = get_settings()
    expires_at = _iso_z(
        moment + timedelta(seconds=max(1.0, float(settings.budget_reservation_ttl_seconds)))
    )
    group_id = f"resvgrp_{secrets.token_hex(10)}"
    max_output = getattr(route, "max_output_tokens", None) if route else None

    def check(
        spend_rows: list[SpendRecord],
        reservation_rows: list[BudgetReservation],
    ) -> tuple[EvaluationResult, list[tuple[str, float]]]:
        statuses: list[BudgetStatus] = []
        reserved_by_id: dict[str, float] = {}
        for budget in matching:
            status, _since, _until = _status_from_rows(budget, spend_rows, now=moment)
            statuses.append(status)
            reserved = 0.0
            for reservation in reservation_rows:
                if reservation.budget_id != budget.id:
                    continue
                if reservation.accepted_at < _since:
                    continue
                if _until is not None and reservation.accepted_at >= _until:
                    continue
                reserved += reservation.cost_usd
            reserved_by_id[budget.id] = round(reserved, 10)

        refusing: list[BudgetStatus] = [
            status for status in statuses if status.budget.on_limit == "refuse"
        ]
        # 1. Settled-spend refusals across every applicable refusing budget.
        exhausted = [status for status in refusing if status.spent_usd >= status.limit_usd - 1e-12]
        if exhausted:
            _raise_budget_exceeded(min(exhausted, key=lambda status: status.tightness))
        reserved_exhausted = [
            status
            for status in refusing
            if status.spent_usd + reserved_by_id.get(status.budget.id, 0.0)
            >= status.limit_usd - 1e-12
        ]
        if reserved_exhausted:
            _raise_budget_exceeded(min(reserved_exhausted, key=lambda status: status.tightness))

        # 2. Worst-case requested output check for every refusing scope.
        worst_refusals: list[BudgetStatus] = []
        inserts: list[tuple[str, float]] = []
        for status in refusing:
            budget = status.budget
            remaining = status.limit_usd - status.spent_usd - reserved_by_id.get(budget.id, 0.0)
            if budget.legacy:
                if route is None:
                    continue
                from opengateway.mojo_bridge.routing import estimate_request_cost_usd

                estimated = estimate_request_cost_usd(route, body)
                if estimated > remaining + 1e-12:
                    _raise_legacy_cost_exceeded(status, estimated)
                if estimated > 0:
                    inserts.append((budget.id, estimated))
                continue
            if not price.known:
                continue
            estimate = worst_case_cost_usd(body, price, max_output_tokens=max_output)
            if estimate > remaining + 1e-12:
                worst_refusals.append(status)
            elif estimate > 0:
                inserts.append((budget.id, estimate))
        if worst_refusals:
            _raise_budget_exceeded(
                min(worst_refusals, key=lambda status: status.tightness),
                message="budget exceeded: worst-case request cost exceeds remaining budget",
            )
        result = EvaluationResult(
            statuses=tuple(statuses),
            headers=_success_headers(statuses),
            has_budget=bool(statuses),
            reservation_id=group_id if inserts else None,
        )
        return result, inserts

    try:
        return cast(
            EvaluationResult,
            target_store.reservation_transaction(
                since=since,
                until=until,
                now_iso=now_text,
                group_id=group_id,
                accepted_at=accepted_at,
                expires_at=expires_at,
                budget_ids=[budget.id for budget in refusing_budgets],
                check=check,
            ),
        )
    except (BudgetExceededError, PriceUnavailableError, LimitsUnavailableError):
        raise
    except Exception as exc:
        logger.error("budget store unavailable during reservation", exc_info=True)
        raise LimitsUnavailableError("budget store unavailable") from exc


def release_reservation(
    reservation_id: str | None, *, store: GovernanceStore | None = None
) -> None:
    """Best-effort release of an unsettled pre-dispatch reservation."""
    if not reservation_id:
        return
    try:
        (store or get_store()).release_reservations(reservation_id)
    except Exception:
        logger.warning("failed to release budget reservation", exc_info=True)


def _raise_budget_exceeded(status: BudgetStatus, message: str | None = None) -> None:
    if status.budget.legacy:
        payload = {
            "scope": status.budget.scope,
            "window": status.budget.window,
            "resets_at": status.resets_at,
            "limit_usd": round(status.limit_usd, 10),
            "spent_usd": round(status.spent_usd, 10),
        }
        raise BudgetExceededError(
            f"budget exceeded: max_cost_usd ${status.limit_usd:.4f}",
            limit=payload,
        )
    raise BudgetExceededError(
        message or "budget exceeded",
        limit=status.limit_payload(),
    )


def _raise_legacy_cost_exceeded(status: BudgetStatus, estimated: float) -> None:
    raise BudgetExceededError(
        (
            "cost budget exceeded: estimated "
            f"${estimated:.4f} > max_cost_usd ${status.limit_usd:.4f}"
        ),
        limit={
            "scope": status.budget.scope,
            "window": status.budget.window,
            "resets_at": status.resets_at,
            "limit_usd": round(status.limit_usd, 10),
            "spent_usd": round(status.spent_usd, 10),
        },
    )


def limits_for_key(
    ctx: LimitContext,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    try:
        target_store = store or get_store()
        moment = (now or now_utc()).astimezone(UTC)
        reaching = [
            budget
            for budget in target_store.list_budgets()
            if not budget.legacy and budget_reaches_key(budget, ctx)
        ]
        legacy = _legacy_cost_budget(ctx, moment)
        if legacy is not None:
            reaching.append(legacy)
        statuses = [compute_status(budget, store=target_store, now=moment) for budget in reaching]
    except Exception as exc:
        logger.error("budget store unavailable for limits endpoint", exc_info=True)
        raise LimitsUnavailableError("budget store unavailable") from exc
    budgets = [status.public_dict() for status in statuses]
    rate_limits: list[dict[str, Any]] = []
    if ctx.rpm_limit is not None:
        rate_limits.append({"kind": "rpm", "limit": ctx.rpm_limit, "window": "minute"})
    if ctx.tpm_limit is not None:
        rate_limits.append({"kind": "tpm", "limit": ctx.tpm_limit, "window": "minute"})
    has_budget = bool(statuses) or ctx.max_budget is not None
    if has_budget:
        settings = get_settings()
        rate_limits.append(
            {
                "kind": "concurrency",
                "scope": "key",
                "limit": settings.budget_key_concurrency,
            }
        )
        seen_scopes: set[tuple[str, str | None]] = set()
        for budget in reaching:
            if budget.scope == "key":
                continue
            identifier = _scope_identity(budget.scope, ctx)
            if (budget.scope, identifier) in seen_scopes:
                continue
            seen_scopes.add((budget.scope, identifier))
            rate_limits.append(
                {
                    "kind": "concurrency",
                    "scope": budget.scope,
                    "limit": settings.budget_scope_concurrency,
                }
            )
    payload: dict[str, Any] = {
        "key_id": ctx.key_id,
        "budgets": budgets,
        "rate_limits": rate_limits,
        "rpm_limit": ctx.rpm_limit,
        "tpm_limit": ctx.tpm_limit,
        "ledger": ledger_status(),
    }
    if ctx.max_budget is not None:
        budgets.append(
            {
                "id": f"legacy-tokens:{ctx.key_id}",
                "scope": "key",
                "target": ctx.key_id,
                "window": "total",
                "mode": "refuse",
                "on_limit": "refuse",
                "limit_tokens": ctx.max_budget,
                "spent_tokens": ctx.budget_used,
                "remaining_tokens": max(0.0, ctx.max_budget - ctx.budget_used),
                "visible": True,
                "legacy": True,
                "resets_at": None,
                "period": "total",
            }
        )
    return payload


# ── Spend recording and retroactive pricing ─────────────────────────────────

_ledger_lock = threading.RLock()
_ledger_last_error: str | None = None


def _spool_path() -> Path:
    settings = get_settings()
    path = Path(settings.budget_spool_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


@contextlib.contextmanager
def _spool_file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl: Any = None
        try:
            import fcntl as _fcntl

            fcntl = _fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            fcntl = None
        try:
            yield
        finally:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_spool_entries(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("ignoring malformed spend spool line")
            continue
        if isinstance(entry, dict) and isinstance(entry.get("record"), dict):
            entries.append(entry)
    return entries


def _write_spool_entries(path: Path, entries: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    payload = "".join(
        json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n" for entry in entries
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _append_spool(record: SpendRecord, reservation_id: str | None) -> None:
    path = _spool_path()
    entry = {"record": record.to_dict(), "reservation_id": reservation_id}
    line = json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n"
    with _ledger_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _spool_file_lock(path), open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


def _pending_spool_count() -> int:
    path = _spool_path()
    try:
        with _spool_file_lock(path):
            return len(_read_spool_entries(path))
    except OSError:
        return 0


def ledger_status() -> dict[str, Any]:
    """Health of the spend ledger and pending durable spool count."""
    pending = _pending_spool_count()
    degraded = pending > 0 or _ledger_last_error is not None
    return {
        "status": "degraded" if degraded else "ok",
        "pending_spooled": pending,
        "last_error": _ledger_last_error,
    }


def flush_spend_spool(store: GovernanceStore | None = None) -> int:
    """Replay durable spooled spend records idempotently. Never raises."""
    global _ledger_last_error
    path = _spool_path()
    with _ledger_lock:
        if not path.exists():
            if _ledger_last_error is not None:
                _ledger_last_error = None
            return 0
        try:
            target_store = store or get_store()
        except Exception as exc:
            _ledger_last_error = type(exc).__name__
            return 0
        with _spool_file_lock(path):
            entries = _read_spool_entries(path)
            if not entries:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                _ledger_last_error = None
                return 0
            flushed = 0
            remaining: list[dict[str, Any]] = []
            for index, entry in enumerate(entries):
                try:
                    record = _spend_record_from_dict(entry["record"])
                    reservation_id = entry.get("reservation_id")
                    target_store.insert_spend(
                        record,
                        release_reservation_id=(str(reservation_id) if reservation_id else None),
                    )
                    flushed += 1
                except Exception as exc:
                    _ledger_last_error = type(exc).__name__
                    remaining = entries[index:]
                    break
            if remaining:
                with contextlib.suppress(OSError):
                    _write_spool_entries(path, remaining)
            else:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                _ledger_last_error = None
            return flushed


def record_spend(
    ctx: LimitContext,
    model: str,
    usage: dict[str, Any],
    *,
    route: Any = None,
    resolved: Any = None,
    used_module: str | None = None,
    accepted_at: str | None = None,
    request_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    reservation_id: str | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    evaluate_alert_rules: bool = True,
) -> SpendRecord | None:
    """Persist one settled request in the cost ledger. Never raises.

    When the ledger is unavailable the record is durably appended to the
    local spool and replayed on later calls. Settlement releases the
    request's pre-dispatch reservation when one was created.
    """
    global _ledger_last_error
    record: SpendRecord
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
        if total <= 0 and prompt <= 0 and completion <= 0:
            if reservation_id:
                release_reservation(reservation_id, store=store)
            return None
        target_store = store or get_store()
    except Exception:
        logger.warning("failed to prepare spend record", exc_info=True)
        return None
    try:
        moment = (now or now_utc()).astimezone(UTC)
        price = price_info_for(model, route=route, resolved=resolved, used_module=used_module)
        prompt, completion, total, cost, priced = settle_cost_usd(usage, price)
        accepted = accepted_at or _iso_z(moment)
        record = SpendRecord(
            id=f"spend_{secrets.token_hex(10)}",
            occurred_at=accepted,
            accepted_at=accepted,
            key_id=ctx.key_id,
            person_id=ctx.person_id,
            model=model,
            workspace_id=ctx.workspace_id,
            org_id=ctx.org_id,
            groups=ctx.groups,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            cost_usd=round(cost, 10),
            priced=priced,
            request_id=request_id,
            metadata=dict(metadata or {}),
        )
    except Exception:
        logger.warning("failed to build spend record", exc_info=True)
        return None
    try:
        with contextlib.suppress(Exception):
            flush_spend_spool(target_store)
        target_store.insert_spend(record, release_reservation_id=reservation_id)
        if _pending_spool_count() == 0:
            _ledger_last_error = None
    except Exception as exc:
        _ledger_last_error = type(exc).__name__
        logger.error(
            "spend_ledger_unavailable",
            extra={"error_type": type(exc).__name__, "record_id": record.id},
        )
        try:
            _append_spool(record, reservation_id)
        except Exception:
            logger.error("failed to spool spend record", exc_info=True)
        return None
    if evaluate_alert_rules:
        try:
            from opengateway.alerts import evaluate_alerts as evaluate_alert_rules_fn

            evaluate_alert_rules_fn(store=target_store, now=moment)
        except Exception:
            logger.warning("failed to evaluate budget alerts", exc_info=True)
    return record


def reprice_unknown_spend(
    model: str,
    input_price_per_1k: float,
    output_price_per_1k: float,
    *,
    store: GovernanceStore | None = None,
) -> int:
    return (store or get_store()).reprice_spend(
        model, float(input_price_per_1k), float(output_price_per_1k)
    )


def spend_report(
    *,
    key_id: str | None = None,
    person_id: str | None = None,
    model: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 200,
    store: GovernanceStore | None = None,
) -> dict[str, Any]:
    rows = (store or get_store()).list_spend(
        since=since,
        until=until,
        key_id=key_id,
        person_id=person_id,
        model=model,
        workspace_id=workspace_id,
        org_id=org_id,
        limit=limit,
    )
    total_cost = round(sum(row.cost_usd for row in rows), 10)
    total_tokens = sum(row.total_tokens for row in rows)
    return {
        "records": [row.to_dict() for row in rows],
        "count": len(rows),
        "total_cost_usd": total_cost,
        "total_tokens": total_tokens,
        "unpriced_count": sum(1 for row in rows if not row.priced),
    }


# ── Concurrency caps ────────────────────────────────────────────────────────

_concurrency_lock = threading.Lock()
_concurrency_counts: dict[tuple[str, str], int] = {}


def reset_concurrency_state() -> None:
    with _concurrency_lock:
        _concurrency_counts.clear()


def _scope_identity(scope: str, ctx: LimitContext) -> str | None:
    if scope == "key":
        return ctx.key_id
    if scope == "person":
        return ctx.person_id
    if scope == "model":
        return ctx.model
    if scope == "workspace":
        return ctx.workspace_id
    if scope == "organisation":
        return ctx.org_id
    if scope == "group":
        return ctx.groups[0] if ctx.groups else None
    return None


class ConcurrencyLease:
    def __init__(self, keys: list[tuple[str, str]]) -> None:
        self._keys = keys
        self._released = False

    def release(self) -> None:
        with _concurrency_lock:
            if self._released:
                return
            self._released = True
            for key in self._keys:
                remaining = _concurrency_counts.get(key, 0) - 1
                if remaining <= 0:
                    _concurrency_counts.pop(key, None)
                else:
                    _concurrency_counts[key] = remaining

    def __enter__(self) -> ConcurrencyLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def acquire_concurrency(
    ctx: LimitContext,
    applicable_budgets: tuple[Budget, ...] | list[Budget],
    *,
    settings: Settings | None = None,
) -> ConcurrencyLease | None:
    """Acquire per-key and per-applicable-scope concurrency slots.

    Returns ``None`` when no budget applies. Over-limit raises
    ``429 rate_limited`` with ``retry-after: 1`` and scope metadata.
    """
    all_budgets = list(applicable_budgets)
    if not all_budgets and ctx.max_budget is None and ctx.max_cost_usd is None:
        return None
    settings = settings or get_settings()
    specs: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str]] = set()

    def add_spec(scope: str, identifier: str | None, cap: int) -> None:
        if not identifier:
            return
        key = (scope, identifier)
        if key in seen:
            return
        seen.add(key)
        specs.append((scope, identifier, max(1, int(cap))))

    add_spec("key", ctx.key_id, settings.budget_key_concurrency)
    for budget in all_budgets:
        if budget.scope == "key":
            continue
        add_spec(
            budget.scope,
            _scope_identity(budget.scope, ctx),
            settings.budget_scope_concurrency,
        )
    with _concurrency_lock:
        for scope, identifier, cap in specs:
            if _concurrency_counts.get((scope, identifier), 0) + 1 > cap:
                raise RateLimitedError(
                    f"concurrency limit exceeded for {scope}",
                    retry_after_s=1.0,
                    extra_headers={
                        "x-og-limit-scope": scope,
                        "x-og-limit-kind": "concurrency",
                    },
                    limit={"scope": scope, "window": "concurrency"},
                )
        for scope, identifier, _cap in specs:
            key = (scope, identifier)
            _concurrency_counts[key] = _concurrency_counts.get(key, 0) + 1
    return ConcurrencyLease([(scope, identifier) for scope, identifier, _ in specs])
