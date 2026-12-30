"""Budget alerts, inbox state and delivery channels (ADR-008, issue #136).

Alerts are raised when spend crosses configured percentages of a budget
limit, once per threshold per period, grouping multiple crossings into a
single alert. Raising a budget limit only re-alerts beyond the previously
reported spend for a threshold; lowering a limit re-alerts thresholds that
are newly exceeded at the lower limit.

Delivery targets are configured through environment variables (SMTP and
Slack) or the minimal admin channel endpoints. Secret values (SMTP
password, Slack webhook URL and tokens) are never returned by any endpoint
once stored. Failed deliveries stay in the delivery log and are retried
with exponential backoff up to a bounded attempt count and time window.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import secrets
import smtplib
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from opengateway.budgets import (
    Budget,
    BudgetStatus,
    GovernanceStore,
    compute_status,
    get_store,
    now_utc,
    parse_iso_safe,
)
from opengateway.config import Settings, get_settings
from opengateway.errors import (
    GatewayError,
    InvalidRequestError,
    PermissionDeniedError,
    RateLimitedError,
)
from opengateway.secure_storage import is_secret_key

logger = logging.getLogger("opengateway.alerts")

ROLES = frozenset(
    {
        "owner",
        "admin",
        "finance",
        "workspace_admin",
        "workspace_developer",
        "member",
        "viewer",
        "workspace_viewer",
    }
)
SECRET_CONFIG_KEYS = frozenset(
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
_SECRET_KEY_MARKERS = (
    "secret",
    "token",
    "password",
    "webhook",
    "api_key",
    "apikey",
    "authorization",
)
_SAFE_CONFIG_KEYS_BY_KIND: dict[str, frozenset[str]] = {
    "email": frozenset({"to", "recipients", "from"}),
    "slack": frozenset({"channel", "username", "icon_emoji", "icon_url"}),
    "slack_app": frozenset({"channel"}),
}
DEFAULT_SLACK_WEBHOOK_HOSTS = frozenset({"hooks.slack.com"})
CHANNEL_KINDS = frozenset({"email", "smtp", "slack", "slack_webhook", "slack_app"})


def _is_secret_config_key(key: str) -> bool:
    lowered = str(key).lower()
    if key in SECRET_CONFIG_KEYS or lowered in SECRET_CONFIG_KEYS:
        return True
    if any(marker in lowered for marker in _SECRET_KEY_MARKERS):
        return True
    return is_secret_key(key)


# ── Actor and visibility matrix ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Actor:
    id: str
    role: str
    key_id: str | None = None
    person_id: str | None = None
    workspace_id: str | None = None
    org_id: str | None = None
    groups: tuple[str, ...] = ()
    workspace_ids: frozenset[str] = frozenset()

    def workspace_scope(self) -> set[str]:
        if self.workspace_ids:
            return set(self.workspace_ids)
        if self.workspace_id is not None:
            return {str(self.workspace_id)}
        return set()

    @classmethod
    def from_auth(cls, auth: Any) -> Actor:
        is_admin = bool(getattr(auth, "is_admin", False))
        role = normalize_role(getattr(auth, "role", None))
        if role is None:
            role = "admin" if is_admin else "workspace_developer"
        user_id = getattr(auth, "user_id", None) or getattr(auth, "person_id", None)
        workspace = getattr(auth, "workspace_id", None) or getattr(auth, "team_id", None)
        return cls(
            id=str(getattr(auth, "key_id", "root")),
            role=role,
            key_id=str(getattr(auth, "key_id", "root")),
            person_id=str(user_id) if user_id else str(getattr(auth, "key_id", "root")),
            workspace_id=str(workspace) if workspace else None,
            org_id=str(auth.org_id) if getattr(auth, "org_id", None) else None,
            groups=tuple(str(group) for group in (getattr(auth, "groups", None) or ())),
        )

    @classmethod
    def from_principal(cls, principal: Any) -> Actor:
        """Map a control-plane AdminPrincipal to an alert actor role."""
        kind = str(getattr(principal, "kind", "") or "")
        preset = getattr(principal, "preset", None)
        org_roles = set(getattr(principal, "org_roles", ()) or ())
        workspace_ids: frozenset[str] = frozenset()
        workspace_id = getattr(principal, "workspace_id", None)
        role: str | None
        if kind in {"root", "legacy_admin"}:
            role = "admin"
        elif kind == "admin_key":
            role = {
                "finance": "finance",
                "viewer": "viewer",
                "workspace-admin": "workspace_admin",
                "workspace_admin": "workspace_admin",
                "operator": "admin",
                "admin": "admin",
                "credential-admin": "admin",
            }.get(str(preset or "admin"), "admin")
        else:
            workspace_roles: dict[str, set[str]] = {}
            if principal.session and getattr(principal, "user_id", None):
                try:
                    from opengateway.control_plane.service import get_control_plane_service

                    service = get_control_plane_service()
                    _scopes, org_roles_active, workspace_scopes = (
                        service.authorization_active_roles(principal)
                    )
                    org_roles = set(org_roles_active)
                    for ws_id, ws_scopes in workspace_scopes.items():
                        if not ws_scopes:
                            continue
                        if "roles:write" in ws_scopes:
                            workspace_roles[ws_id] = {"workspace_admin"}
                        elif "keys:write" in ws_scopes:
                            workspace_roles[ws_id] = {"workspace_developer"}
                        else:
                            workspace_roles[ws_id] = {"workspace_viewer"}
                except Exception:
                    workspace_roles = {}
            if "owner" in org_roles:
                role = "owner"
            elif "admin" in org_roles:
                role = "admin"
            elif "viewer" in org_roles:
                role = "viewer"
            elif "member" in org_roles:
                role = "member"
            elif workspace_roles:
                flattened = {item for values in workspace_roles.values() for item in values}
                if "workspace_admin" in flattened:
                    role = "workspace_admin"
                elif "workspace_developer" in flattened:
                    role = "workspace_developer"
                else:
                    role = "workspace_viewer"
                workspace_ids = frozenset(workspace_roles)
                if workspace_id is None and len(workspace_ids) == 1:
                    workspace_id = next(iter(workspace_ids))
            else:
                role = "member"
        user_id = getattr(principal, "user_id", None)
        org_id: str | None = None
        try:
            from opengateway.control_plane.service import get_control_plane_service

            org_id = get_control_plane_service().current_org_id()
        except Exception:
            org_id = None
        return cls(
            id=str(getattr(principal, "id", "unknown")),
            role=role or "member",
            key_id=None,
            person_id=str(user_id) if user_id else None,
            workspace_id=str(workspace_id) if workspace_id else None,
            org_id=org_id,
            groups=(),
            workspace_ids=workspace_ids,
        )

    @classmethod
    def from_channel(
        cls,
        channel: dict[str, Any],
        recipient: str,
        overrides: dict[str, Any] | None = None,
    ) -> Actor:
        overrides = overrides or {}
        config = channel.get("config") or {}
        role = normalize_role(overrides.get("role") or channel.get("recipient_role")) or "admin"
        return cls(
            id=f"recipient:{channel.get('id')}:{recipient}",
            role=role,
            key_id=overrides.get("key_id") or config.get("key_id"),
            person_id=overrides.get("person_id") or config.get("person_id"),
            workspace_id=overrides.get("workspace_id") or channel.get("workspace_id"),
            org_id=overrides.get("org_id") or channel.get("org_id"),
        )


def normalize_role(role: Any) -> str | None:
    if role is None:
        return None
    normalized = str(role).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "org_owner": "owner",
        "org_admin": "admin",
        "org_viewer": "viewer",
        "developer": "workspace_developer",
        "workspace_member": "member",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized in ROLES:
        return normalized
    return None


def alert_visibility(actor: Actor, alert: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(can_view, amounts_visible)`` per the documented matrix.

    - owner / admin / finance: all alerts, amounts visible (scoped to org
      when both actor and alert carry an organisation id).
    - workspace_admin: alerts for their workspace or their own key/person,
      never organisation-scoped alerts; amounts visible.
    - workspace_developer / member: only key/person alerts targeting the
      actor; amounts visible.
    - viewer / workspace_viewer: org/workspace alerts within their scope,
      metadata only (amounts redacted).
    """
    role = actor.role
    alert_org = alert.get("org_id")
    alert_workspace = alert.get("workspace_id")
    workspace_scope = actor.workspace_scope()
    if role in {"owner", "admin", "finance"}:
        if actor.org_id and alert_org and actor.org_id != alert_org:
            return (False, False)
        if workspace_scope:
            if alert.get("scope") == "organisation":
                return (False, False)
            if alert_workspace not in workspace_scope:
                return (False, False)
        return (True, True)
    if role == "workspace_admin":
        if alert.get("scope") == "organisation":
            return (False, False)
        if actor.org_id and alert_org and actor.org_id != alert_org:
            return (False, False)
        own = (alert.get("scope") == "key" and alert.get("key_id") == actor.key_id) or (
            alert.get("scope") == "person"
            and alert.get("person_id") in {actor.person_id, actor.key_id}
        )
        in_workspace = alert_workspace is not None and alert_workspace in workspace_scope
        if own or in_workspace:
            return (True, True)
        return (False, False)
    if role in {"workspace_developer", "member"}:
        own = (alert.get("scope") == "key" and alert.get("key_id") == actor.key_id) or (
            alert.get("scope") == "person"
            and alert.get("person_id") in {actor.person_id, actor.key_id}
        )
        return (own, own)
    if role == "viewer":
        if actor.org_id and alert_org and actor.org_id != alert_org:
            return (False, False)
        if (
            workspace_scope
            and alert.get("scope") != "organisation"
            and alert_workspace not in workspace_scope
        ):
            return (False, False)
        if alert_workspace and alert.get("scope") not in {
            "workspace",
            "key",
            "person",
            "model",
        }:
            return (False, False)
        return (True, False)
    if role == "workspace_viewer":
        if alert.get("scope") == "organisation":
            return (False, False)
        if actor.org_id and alert_org and actor.org_id != alert_org:
            return (False, False)
        if alert_workspace is None or alert_workspace not in workspace_scope:
            return (False, False)
        if alert.get("scope") not in {"workspace", "key", "person", "model"}:
            return (False, False)
        return (True, False)
    own = (alert.get("scope") == "key" and alert.get("key_id") == actor.key_id) or (
        alert.get("scope") == "person" and alert.get("person_id") in {actor.person_id, actor.key_id}
    )
    return (own, own)


# ── Alert evaluation ────────────────────────────────────────────────────────


def _threshold_list(budget: Budget, settings: Settings) -> list[float]:
    if budget.thresholds:
        return sorted(float(value) for value in budget.thresholds)
    return sorted(float(value) for value in settings.alert_thresholds)


def _alert_identifiers(budget: Budget) -> dict[str, Any]:
    key_id = budget.target if budget.scope == "key" and budget.target != "*" else None
    person_id = budget.target if budget.scope == "person" and budget.target != "*" else None
    model = budget.target if budget.scope == "model" and budget.target != "*" else None
    workspace_id = (
        budget.target
        if budget.scope == "workspace"
        else (None if budget.workspace_id in (None, "*") else budget.workspace_id)
    )
    org_id = (
        budget.target
        if budget.scope == "organisation"
        else (None if budget.org_id in (None, "*") else budget.org_id)
    )
    groups = [budget.target] if budget.scope == "group" and budget.target != "*" else []
    return {
        "key_id": key_id,
        "person_id": person_id,
        "model": model,
        "workspace_id": workspace_id,
        "org_id": org_id,
        "groups": groups,
    }


def _prior_reports(alerts: list[dict[str, Any]]) -> dict[float, dict[str, Any]]:
    prior: dict[float, dict[str, Any]] = {}
    for alert in sorted(alerts, key=lambda item: (item.get("created_at", ""), item.get("id", ""))):
        for threshold in alert.get("thresholds") or [alert.get("threshold_percent")]:
            if threshold is None:
                continue
            prior[float(threshold)] = {
                "limit_usd": float(alert["limit_usd"]),
                "spent_usd": float(alert["spent_usd"]),
                "created_at": alert.get("created_at"),
            }
    return prior


def _thresholds_to_alert(
    budget: Budget,
    status: BudgetStatus,
    thresholds: list[float],
    prior: dict[float, dict[str, Any]],
) -> list[float]:
    if budget.limit_usd <= 0:
        return []
    percent = (status.spent_usd / budget.limit_usd) * 100.0
    selected: list[float] = []
    for threshold in thresholds:
        if percent + 1e-9 < threshold:
            continue
        previous = prior.get(float(threshold))
        if previous is None:
            selected.append(threshold)
            continue
        # Once per threshold per period. Raising a limit keeps previously
        # reported thresholds reported, so only thresholds beyond them alert;
        # lowering a limit re-alerts the crossed thresholds once at the new
        # lower limit to reflect the increased severity.
        if budget.limit_usd < previous["limit_usd"] - 1e-9:
            selected.append(threshold)
    return selected


_evaluation_lock = threading.RLock()


def evaluate_alerts(
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    budget_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all budgets and raise grouped alerts for new crossings."""
    with _evaluation_lock:
        return _evaluate_alerts(store=store, now=now, budget_ids=budget_ids)


def _evaluate_alerts(
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    budget_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    target_store = store or get_store()
    settings = get_settings()
    moment = (now or now_utc()).astimezone(UTC)
    _cleanup_retention(target_store, settings, moment)
    budgets = target_store.list_budgets()
    if budget_ids is not None:
        wanted = set(budget_ids)
        budgets = [budget for budget in budgets if budget.id in wanted]
    created: list[dict[str, Any]] = []
    for budget in budgets:
        if budget.legacy:
            continue
        status = compute_status(budget, store=target_store, now=moment)
        thresholds = _threshold_list(budget, settings)
        existing = target_store.list_alerts(budget_id=budget.id, period_key=status.period_key)
        prior = _prior_reports(existing)
        crossed = _thresholds_to_alert(budget, status, thresholds, prior)
        if not crossed:
            continue
        identifiers = _alert_identifiers(budget)
        threshold_percent = max(crossed)
        percent = (status.spent_usd / budget.limit_usd) * 100.0 if budget.limit_usd > 0 else 0.0
        alert = {
            "id": f"alr_{secrets.token_hex(10)}",
            "budget_id": budget.id,
            "scope": budget.scope,
            "target": budget.target,
            "window": budget.window,
            "period_key": status.period_key,
            "window_start": status.window_start,
            "window_end": status.window_end,
            "resets_at": status.resets_at,
            "thresholds": crossed,
            "threshold_percent": threshold_percent,
            "limit_usd": round(status.limit_usd, 10),
            "spent_usd": round(status.spent_usd, 10),
            "message": (
                f"budget {budget.scope} {budget.window} crossed "
                f"{', '.join(f'{value:g}%' for value in crossed)} "
                f"at {percent:.2f}%"
            ),
            **identifiers,
            "created_at": moment.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        }
        claim_key = "|".join(
            [
                budget.id,
                status.period_key,
                f"{threshold_percent:g}",
                f"{alert['limit_usd']:g}",
                ",".join(f"{float(value):g}" for value in sorted(crossed)),
            ]
        )
        claim = getattr(target_store, "claim_alert", None)
        if callable(claim) and not claim(claim_key, alert["id"], alert["created_at"]):
            continue
        if not target_store.insert_alert(alert):
            continue
        created.append(alert)
        _dispatch_alert(alert, target_store, settings, moment)
    # Process any deliveries whose retry backoff has elapsed.
    process_due_deliveries(store=target_store, now=moment)
    return created


def _cleanup_retention(store: GovernanceStore, settings: Settings, now: datetime) -> None:
    cutoff = now - timedelta(days=max(0.0, settings.alert_retention_days))
    cutoff_iso = cutoff.isoformat(timespec="microseconds").replace("+00:00", "Z")
    with contextlib.suppress(Exception):
        store.delete_alerts_before(cutoff_iso)
        store.delete_deliveries_before(cutoff_iso)


# ── Inbox ───────────────────────────────────────────────────────────────────


def _alert_read_state(
    alert: dict[str, Any],
    read_ids: set[str],
    settings: Settings,
    now: datetime,
) -> bool:
    if alert["id"] in read_ids:
        return True
    created = parse_iso_safe(alert.get("created_at"), fallback=now)
    return created <= now - timedelta(days=max(0.0, settings.alert_read_after_days))


def _format_alert(
    alert: dict[str, Any],
    actor: Actor,
    *,
    read: bool,
    amounts: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": alert["id"],
        "budget_id": alert["budget_id"],
        "scope": alert["scope"],
        "target": alert.get("target"),
        "window": alert["window"],
        "period": alert["period_key"],
        "thresholds": alert.get("thresholds", []),
        "threshold_percent": alert.get("threshold_percent"),
        "message": alert.get("message"),
        "resets_at": alert.get("resets_at"),
        "created_at": alert["created_at"],
        "read": read,
        "unread": not read,
        "amounts_visible": amounts,
    }
    if amounts:
        payload.update(
            {
                "limit_usd": alert.get("limit_usd"),
                "spent_usd": alert.get("spent_usd"),
            }
        )
    return payload


def list_visible_alerts(
    actor: Actor,
    *,
    only_unread: bool = False,
    limit: int = 100,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    target_store = store or get_store()
    settings = get_settings()
    moment = (now or now_utc()).astimezone(UTC)
    retention_cutoff = moment - timedelta(days=max(0.0, settings.alert_retention_days))
    read_ids = target_store.list_read_ids(actor.id)
    results: list[dict[str, Any]] = []
    for alert in target_store.list_alerts():
        created = parse_iso_safe(alert.get("created_at"), fallback=moment)
        if created < retention_cutoff:
            continue
        can_view, amounts = alert_visibility(actor, alert)
        if not can_view:
            continue
        read = _alert_read_state(alert, read_ids, settings, moment)
        if only_unread and read:
            continue
        results.append(_format_alert(alert, actor, read=read, amounts=amounts))
        if len(results) >= max(1, limit):
            break
    return results


def unread_count(
    actor: Actor,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> int:
    return len(list_visible_alerts(actor, only_unread=True, limit=100_000, store=store, now=now))


def mark_alert_read(
    alert_id: str,
    actor: Actor,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    target_store = store or get_store()
    alert = target_store.get_alert(alert_id)
    if alert is None:
        raise GatewayError("alert not found", code="not_found")
    can_view, amounts = alert_visibility(actor, alert)
    if not can_view:
        raise PermissionDeniedError("alert is not visible to this actor")
    moment = (now or now_utc()).astimezone(UTC)
    timestamp = moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    target_store.mark_alert_read(alert_id, actor.id, timestamp)
    return _format_alert(alert, actor, read=True, amounts=amounts)


def mark_all_alerts_read(
    actor: Actor,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> int:
    target_store = store or get_store()
    moment = (now or now_utc()).astimezone(UTC)
    timestamp = moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    marked = 0
    for alert in list_visible_alerts(actor, store=target_store, now=moment, limit=100_000):
        if alert["read"]:
            continue
        target_store.mark_alert_read(alert["id"], actor.id, timestamp)
        marked += 1
    return marked


# ── Channels ────────────────────────────────────────────────────────────────


def _normalize_channel_kind(kind: str) -> str:
    normalized = str(kind or "").strip().lower().replace("-", "_")
    aliases = {"smtp": "email", "mail": "email", "slack_webhook": "slack"}
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"email", "slack", "slack_app"}:
        raise InvalidRequestError(f"invalid alert channel kind: {kind}")
    return normalized


def _config_has_secret(config: Any) -> bool:
    if isinstance(config, dict):
        for key, value in config.items():
            if _is_secret_config_key(str(key)):
                return True
            if _config_has_secret(value):
                return True
    elif isinstance(config, (list, tuple)):
        return any(_config_has_secret(item) for item in config)
    return False


def _redact_config_value(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_secret_config_key(key_text):
                continue
            result[key_text] = _redact_config_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact_config_value(item) for item in value]
    return value


def channel_summary(channel: dict[str, Any]) -> dict[str, Any]:
    """Public channel view. Only allowlisted, recursively redacted fields."""
    config = channel.get("config") or {}
    allowed = _SAFE_CONFIG_KEYS_BY_KIND.get(str(channel.get("kind") or ""), frozenset())
    safe_config = _redact_config_value(
        {
            key: value
            for key, value in config.items()
            if key in allowed and not _is_secret_config_key(str(key))
        }
    )
    return {
        "id": channel["id"],
        "name": channel["name"],
        "kind": channel["kind"],
        "config": safe_config,
        "recipient_role": channel.get("recipient_role", "admin"),
        "workspace_id": channel.get("workspace_id"),
        "org_id": channel.get("org_id"),
        "has_secrets": _config_has_secret(config),
        "created_at": channel["created_at"],
        "updated_at": channel["updated_at"],
    }


def list_channels(store: GovernanceStore | None = None) -> list[dict[str, Any]]:
    return [channel_summary(channel) for channel in (store or get_store()).list_channels()]


def get_channel_summary(
    channel_id: str, store: GovernanceStore | None = None
) -> dict[str, Any] | None:
    channel = (store or get_store()).get_channel(channel_id)
    return channel_summary(channel) if channel is not None else None


def create_channel(
    *,
    name: str,
    kind: str,
    config: dict[str, Any] | None = None,
    recipient_role: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    channel_id: str | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not str(name or "").strip():
        raise InvalidRequestError("channel name is required")
    norm_kind = _normalize_channel_kind(kind)
    config = dict(config or {})
    if norm_kind == "email" and not config.get("to") and not config.get("recipients"):
        raise InvalidRequestError("email channel requires 'to' or 'recipients'")
    if norm_kind == "slack":
        if not config.get("webhook_url"):
            raise InvalidRequestError("slack channel requires webhook_url")
        validate_webhook_destination(str(config["webhook_url"]), get_settings())
    if norm_kind == "slack_app" and (not config.get("bot_token") or not config.get("channel")):
        raise InvalidRequestError("slack_app channel requires bot_token and channel")
    if recipient_role is not None:
        role = normalize_role(recipient_role)
        if role is None:
            raise InvalidRequestError(f"invalid recipient_role: {recipient_role}")
    elif workspace_id is not None:
        role = "workspace_viewer"
    else:
        role = "admin"
    if workspace_id is not None and role in {"admin", "owner", "finance"}:
        raise PermissionDeniedError(
            "workspace-scoped alert channels cannot use an organisation-wide recipient role"
        )
    if channel_id is not None:
        channel_id = str(channel_id).strip()
        if not channel_id:
            raise InvalidRequestError("channel id must not be empty")
        if (store or get_store()).get_channel(channel_id) is not None:
            raise InvalidRequestError("alert channel id already exists")
    moment = (now or now_utc()).astimezone(UTC)
    timestamp = moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    record = {
        "id": channel_id or f"ch_{secrets.token_hex(8)}",
        "name": str(name).strip(),
        "kind": norm_kind,
        "config": config,
        "recipient_role": role,
        "workspace_id": workspace_id,
        "org_id": org_id,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    (store or get_store()).save_channel(record)
    return channel_summary(record)


def update_channel(
    channel_id: str,
    *,
    name: str | None = None,
    config: dict[str, Any] | None = None,
    recipient_role: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    target_store = store or get_store()
    existing = target_store.get_channel(channel_id)
    if existing is None:
        raise GatewayError("alert channel not found", code="not_found")
    if workspace_id is not None and workspace_id != existing.get("workspace_id"):
        raise InvalidRequestError("alert channel workspace scope cannot be changed")
    if org_id is not None and org_id != existing.get("org_id"):
        raise InvalidRequestError("alert channel organisation scope cannot be changed")
    if recipient_role is not None:
        new_role = normalize_role(recipient_role)
        if new_role is None:
            raise InvalidRequestError(f"invalid recipient_role: {recipient_role}")
    else:
        new_role = str(existing.get("recipient_role") or "admin")
    if existing.get("workspace_id") is not None and new_role in {"admin", "owner", "finance"}:
        raise PermissionDeniedError(
            "workspace-scoped alert channels cannot use an organisation-wide recipient role"
        )
    merged = dict(existing["config"])
    if config is not None:
        merged.update(config)
    if existing.get("kind") == "slack":
        if not merged.get("webhook_url"):
            raise InvalidRequestError("slack channel requires webhook_url")
        validate_webhook_destination(str(merged["webhook_url"]), get_settings())
    moment = (now or now_utc()).astimezone(UTC)
    timestamp = moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    record = {
        **existing,
        "name": name.strip() if name else existing["name"],
        "config": merged,
        "recipient_role": new_role,
        "workspace_id": existing["workspace_id"],
        "org_id": existing["org_id"],
        "updated_at": timestamp,
    }
    target_store.save_channel(record)
    return channel_summary(record)


def delete_channel(channel_id: str, store: GovernanceStore | None = None) -> bool:
    return (store or get_store()).delete_channel(channel_id)


def _env_channels(settings: Settings) -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    timestamp = "1970-01-01T00:00:00.000000Z"
    if settings.smtp_host and settings.alert_email_to:
        recipients = [part.strip() for part in settings.alert_email_to.split(",") if part.strip()]
        if recipients:
            channels.append(
                {
                    "id": "env:smtp",
                    "name": "SMTP (environment)",
                    "kind": "email",
                    "config": {"to": recipients, "from": settings.smtp_from},
                    "recipient_role": "admin",
                    "workspace_id": None,
                    "org_id": None,
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
            )
    if settings.slack_webhook_url:
        channels.append(
            {
                "id": "env:slack",
                "name": "Slack webhook (environment)",
                "kind": "slack",
                "config": {"webhook_url": settings.slack_webhook_url},
                "recipient_role": "admin",
                "workspace_id": None,
                "org_id": None,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
        )
    elif settings.slack_bot_token and settings.slack_channel:
        channels.append(
            {
                "id": "env:slack-app",
                "name": "Slack app (environment)",
                "kind": "slack_app",
                "config": {
                    "bot_token": settings.slack_bot_token,
                    "channel": settings.slack_channel,
                },
                "recipient_role": "admin",
                "workspace_id": None,
                "org_id": None,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
        )
    return channels


def _all_channels(store: GovernanceStore, settings: Settings) -> list[dict[str, Any]]:
    return _env_channels(settings) + store.list_channels()


def _find_channel(
    channel_id: str | None, store: GovernanceStore, settings: Settings
) -> dict[str, Any] | None:
    if channel_id is None:
        return None
    for channel in _all_channels(store, settings):
        if channel["id"] == channel_id:
            return channel
    return None


# ── Delivery ────────────────────────────────────────────────────────────────

_connection_lock = threading.Lock()
_active_connections = 0
_test_send_lock = threading.Lock()
_test_send_times: dict[tuple[str, str], datetime] = {}


def reset_delivery_state() -> None:
    global _active_connections
    with _connection_lock:
        _active_connections = 0
    with _test_send_lock:
        _test_send_times.clear()


@contextlib.contextmanager
def _connection_slot(settings: Settings) -> Iterator[None]:
    global _active_connections
    cap = max(1, int(settings.alert_max_connections))
    with _connection_lock:
        if _active_connections >= cap:
            raise GatewayError("alert delivery connection cap reached", code="upstream_error")
        _active_connections += 1
    try:
        yield
    finally:
        with _connection_lock:
            _active_connections = max(0, _active_connections - 1)


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _channel_recipients(channel: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    config = channel.get("config") or {}
    if channel["kind"] == "email":
        recipients = config.get("recipients")
        result: list[tuple[str, dict[str, Any]]] = []
        if isinstance(recipients, list):
            for item in recipients:
                if isinstance(item, dict) and item.get("address"):
                    result.append((str(item["address"]), item))
                elif isinstance(item, str) and item:
                    result.append((item, {}))
        to_value = config.get("to")
        if isinstance(to_value, str):
            for part in to_value.split(","):
                address = part.strip()
                if address:
                    result.append((address, {}))
        elif isinstance(to_value, list):
            for item in to_value:
                if isinstance(item, dict) and item.get("address"):
                    result.append((str(item["address"]), item))
                elif isinstance(item, str) and item:
                    result.append((item, {}))
        seen: set[str] = set()
        unique: list[tuple[str, dict[str, Any]]] = []
        for address, metadata in result:
            if address not in seen:
                seen.add(address)
                unique.append((address, metadata))
        return unique
    if channel["kind"] == "slack":
        return [("slack-webhook", {})]
    channel_name = str(config.get("channel") or "slack")
    return [(channel_name, {})]


def _render_alert_message(alert: dict[str, Any], *, include_amounts: bool) -> tuple[str, str]:
    thresholds = ", ".join(f"{value:g}%" for value in alert.get("thresholds", []))
    subject = f"OpenGateway budget alert: {alert['scope']} {alert['window']} ({thresholds})"
    lines = [alert.get("message") or subject]
    if include_amounts:
        lines.append(
            f"Spent ${float(alert['spent_usd']):.6f} of ${float(alert['limit_usd']):.6f} limit."
        )
    else:
        lines.append("Amounts are restricted for this recipient role.")
    if alert.get("resets_at"):
        lines.append(f"Resets at {alert['resets_at']}.")
    else:
        lines.append("This budget window does not reset.")
    lines.append(f"Alert id: {alert['id']}")
    lines.append(f"Budget id: {alert['budget_id']}")
    return subject, "\n".join(lines)


def _dispatch_alert(
    alert: dict[str, Any],
    store: GovernanceStore,
    settings: Settings,
    moment: datetime,
) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    for channel in _all_channels(store, settings):
        for recipient, overrides in _channel_recipients(channel):
            actor = Actor.from_channel(channel, recipient, overrides)
            can_view, amounts = alert_visibility(actor, alert)
            if not can_view:
                continue
            subject, body = _render_alert_message(alert, include_amounts=amounts)
            timestamp = _timestamp(moment)
            delivery = {
                "id": f"dlv_{secrets.token_hex(10)}",
                "alert_id": alert["id"],
                "channel_id": channel["id"],
                "channel_kind": channel["kind"],
                "recipient": recipient,
                "recipient_role": actor.role,
                "redacted": not amounts,
                "status": "pending",
                "attempts": 0,
                "max_attempts": max(1, int(settings.alert_delivery_max_attempts)),
                "last_error": None,
                "payload": {"subject": subject, "body": body},
                "created_at": timestamp,
                "updated_at": timestamp,
                "next_attempt_at": None,
                "sent_at": None,
            }
            store.save_delivery(delivery)
            created.append(delivery)
            attempt_delivery(delivery["id"], store=store, now=moment, settings=settings)
    return created


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    """Validated destination with a pinned IP for the outbound connection."""

    url: str
    pinned_url: str
    host: str
    host_header: str
    port: int
    resolved_ip: str | None
    pin: bool
    https: bool


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    ):
        return False
    return bool(ip.is_global)


def validate_webhook_destination(url: str, settings: Settings) -> WebhookTarget:
    """Validate an alert webhook destination and resolve it once for pinning.

    Default policy: HTTPS only, host in ``hooks.slack.com`` or
    ``ALERT_WEBHOOK_ALLOWED_HOSTS``, and every resolved address must be
    globally routable (no loopback, private, link-local, metadata, CGNAT,
    multicast or reserved ranges). ``ALERT_ALLOW_PRIVATE_WEBHOOKS=1`` is an
    explicit local/test override.
    """
    raw = str(url or "").strip()
    if not raw:
        raise InvalidRequestError("webhook_url is required")
    try:
        parts = urlsplit(raw)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise InvalidRequestError("webhook_url is not a valid URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise InvalidRequestError("webhook_url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise InvalidRequestError("webhook_url must not include credentials")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise InvalidRequestError("webhook_url must include a host")
    if any(ch.isspace() or ord(ch) < 32 for ch in host):
        raise InvalidRequestError("webhook_url host is invalid")
    allow_private = bool(settings.alert_allow_private_webhooks)
    if not allow_private:
        allowed_hosts = DEFAULT_SLACK_WEBHOOK_HOSTS | {
            item.lower().rstrip(".") for item in settings.alert_webhook_allowed_hosts
        }
        if host not in allowed_hosts:
            raise InvalidRequestError(
                f"webhook host {host!r} is not allowed; configure "
                "ALERT_WEBHOOK_ALLOWED_HOSTS or use hooks.slack.com"
            )
        if scheme != "https":
            raise InvalidRequestError("webhook_url must use https")
        if host in DEFAULT_SLACK_WEBHOOK_HOSTS and port != 443:
            raise InvalidRequestError("Slack webhooks must use port 443")

    resolved_ip: str | None = None
    dns_failed = False
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        infos = []
        dns_failed = True
        if not (not allow_private and host in DEFAULT_SLACK_WEBHOOK_HOSTS):
            raise InvalidRequestError(f"webhook host could not be resolved: {host}") from exc
    addresses: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if not allow_private and not _is_public_ip(addr):
            raise InvalidRequestError(
                "webhook destination resolves to a private, loopback, link-local "
                "or metadata address"
            )
        if addr not in addresses:
            addresses.append(addr)
    if addresses:
        resolved_ip = addresses[0]

    host_header = parts.netloc
    if resolved_ip is not None:
        ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
        default_port = 443 if scheme == "https" else 80
        pinned_netloc = ip_host if port == default_port else f"{ip_host}:{port}"
        pinned_url = urlunsplit((scheme, pinned_netloc, parts.path or "/", parts.query, ""))
        pin = True
    else:
        pinned_url = urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))
        pin = False
    if dns_failed:
        pin = False
    return WebhookTarget(
        url=raw,
        pinned_url=pinned_url,
        host=host,
        host_header=host_header,
        port=port,
        resolved_ip=resolved_ip,
        pin=pin,
        https=scheme == "https",
    )


def _send_email(
    *,
    settings: Settings,
    recipient: str,
    subject: str,
    body: str,
    sender: str | None = None,
) -> None:
    if not settings.smtp_host:
        raise GatewayError("SMTP host is not configured", code="upstream_error")
    message = EmailMessage()
    message["From"] = sender or settings.smtp_from
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    with _connection_slot(settings):
        client: smtplib.SMTP | None = None
        try:
            if settings.smtp_ssl:
                client = smtplib.SMTP_SSL(settings.smtp_host, int(settings.smtp_port), timeout=10)
            else:
                client = smtplib.SMTP(settings.smtp_host, int(settings.smtp_port), timeout=10)
                if settings.smtp_use_tls:
                    try:
                        client.starttls()
                    except Exception as exc:
                        raise GatewayError(
                            "SMTP STARTTLS upgrade failed; refusing to send alert "
                            "credentials or contents over plaintext",
                            code="upstream_error",
                        ) from exc
            if settings.smtp_username:
                client.login(settings.smtp_username, settings.smtp_password or "")
            client.sendmail(message["From"], [recipient], message.as_string())
        finally:
            if client is not None:
                with contextlib.suppress(Exception):
                    client.quit()


def _send_slack_webhook(webhook_url: str, text: str, settings: Settings) -> None:
    import httpx

    target = validate_webhook_destination(webhook_url, settings)
    headers = {"Host": target.host_header}
    extensions: dict[str, Any] = {}
    if target.pin and target.https:
        extensions["sni_hostname"] = target.host
    request_url = target.pinned_url if target.pin else target.url
    with _connection_slot(settings):
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            response = client.post(
                request_url,
                json={"text": text},
                headers=headers,
                extensions=extensions or None,
            )
        if response.status_code >= 400:
            raise GatewayError(
                f"slack webhook returned {response.status_code}", code="upstream_error"
            )


def _send_slack_app(bot_token: str, channel: str, text: str, settings: Settings) -> None:
    import httpx

    with _connection_slot(settings):
        response = httpx.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {bot_token}"},
            json={"channel": channel, "text": text},
            timeout=10.0,
        )
        if response.status_code >= 400:
            raise GatewayError(f"slack app returned {response.status_code}", code="upstream_error")
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise GatewayError(
                f"slack app error: {payload.get('error', 'unknown')}",
                code="upstream_error",
            )


def _deliver_payload(
    *,
    settings: Settings,
    kind: str,
    recipient: str,
    config: dict[str, Any],
    subject: str,
    body: str,
) -> None:
    if kind == "email":
        _send_email(
            settings=settings,
            recipient=recipient,
            subject=subject,
            body=body,
            sender=config.get("from"),
        )
        return
    if kind == "slack":
        webhook_url = config.get("webhook_url") or settings.slack_webhook_url
        if not webhook_url:
            raise GatewayError("Slack webhook URL is not configured", code="upstream_error")
        _send_slack_webhook(str(webhook_url), f"*{subject}*\n{body}", settings)
        return
    if kind == "slack_app":
        token = config.get("bot_token") or settings.slack_bot_token
        channel = config.get("channel") or settings.slack_channel or recipient
        if not token or not channel:
            raise GatewayError("Slack app token/channel is not configured", code="upstream_error")
        _send_slack_app(str(token), str(channel), f"*{subject}*\n{body}", settings)
        return
    raise GatewayError(f"unsupported alert channel kind: {kind}", code="upstream_error")


def attempt_delivery(
    delivery_id: str,
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    target_store = store or get_store()
    settings = settings or get_settings()
    moment = (now or now_utc()).astimezone(UTC)
    delivery = target_store.get_delivery(delivery_id)
    if delivery is None:
        raise GatewayError("delivery not found", code="not_found")
    if delivery["status"] == "sent":
        return delivery
    if int(delivery.get("attempts", 0)) >= int(delivery.get("max_attempts", 10)):
        return delivery
    created = parse_iso_safe(delivery.get("created_at"), fallback=moment)
    window_end = created + timedelta(hours=max(0.0, settings.alert_delivery_window_hours))
    if moment > window_end:
        delivery.update(
            {
                "status": "failed",
                "next_attempt_at": None,
                "last_error": delivery.get("last_error") or "delivery retry window expired",
                "updated_at": _timestamp(moment),
            }
        )
        target_store.save_delivery(delivery)
        return delivery

    claim_token = secrets.token_hex(12)
    claim = getattr(target_store, "claim_delivery", None)
    release = getattr(target_store, "release_delivery_claim", None)
    if callable(claim) and not claim(
        delivery_id,
        claim_token,
        _timestamp(moment),
        _timestamp(moment + timedelta(seconds=300)),
    ):
        return target_store.get_delivery(delivery_id) or delivery
    try:
        refreshed = target_store.get_delivery(delivery_id)
        if refreshed is not None:
            delivery = refreshed
        if delivery["status"] == "sent":
            return delivery
        if int(delivery.get("attempts", 0)) >= int(delivery.get("max_attempts", 10)):
            return delivery
        channel = _find_channel(delivery.get("channel_id"), target_store, settings)
        attempts = int(delivery.get("attempts", 0)) + 1
        if channel is None:
            error_message = "alert channel not found"
            _record_delivery_failure(
                delivery, target_store, settings, moment, attempts, window_end, error_message
            )
            return target_store.get_delivery(delivery_id) or delivery
        payload = delivery.get("payload") or {}
        try:
            _deliver_payload(
                settings=settings,
                kind=channel["kind"],
                recipient=str(delivery.get("recipient") or ""),
                config=channel.get("config") or {},
                subject=str(payload.get("subject") or "OpenGateway budget alert"),
                body=str(payload.get("body") or ""),
            )
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"[:500]
            if isinstance(exc, GatewayError):
                error_message = exc.message[:500]
            error_message = scrub_secrets(error_message, channel.get("config") or {})
            _record_delivery_failure(
                delivery, target_store, settings, moment, attempts, window_end, error_message
            )
            return target_store.get_delivery(delivery_id) or delivery
        delivery.update(
            {
                "status": "sent",
                "attempts": attempts,
                "last_error": None,
                "updated_at": _timestamp(moment),
                "next_attempt_at": None,
                "sent_at": _timestamp(moment),
            }
        )
        target_store.save_delivery(delivery)
        return delivery
    finally:
        if callable(release):
            with contextlib.suppress(Exception):
                release(delivery_id, claim_token)


def _iter_secret_values(config: Any) -> Iterator[str]:
    if isinstance(config, dict):
        for key, value in config.items():
            if _is_secret_config_key(str(key)) and isinstance(value, str) and value:
                yield value
            elif isinstance(value, (dict, list, tuple)):
                yield from _iter_secret_values(value)
    elif isinstance(config, (list, tuple)):
        for item in config:
            yield from _iter_secret_values(item)


def scrub_secrets(text: str, config: dict[str, Any] | None) -> str:
    """Replace configured secret values so logs and errors never leak them."""
    cleaned = text
    for value in _iter_secret_values(config or {}):
        cleaned = cleaned.replace(value, "***")
    return cleaned


def _record_delivery_failure(
    delivery: dict[str, Any],
    store: GovernanceStore,
    settings: Settings,
    moment: datetime,
    attempts: int,
    window_end: datetime,
    error_message: str,
) -> None:
    max_attempts = int(delivery.get("max_attempts", 10))
    exhausted = attempts >= max_attempts
    base = max(0.0, float(settings.alert_delivery_backoff_seconds))
    next_at: datetime | None = None
    if not exhausted:
        delay = min(3600.0, base * (2 ** max(0, attempts - 1)))
        candidate = moment + timedelta(seconds=delay)
        if candidate <= window_end:
            next_at = candidate
        else:
            exhausted = True
    delivery.update(
        {
            "status": "failed",
            "attempts": attempts,
            "last_error": error_message,
            "updated_at": _timestamp(moment),
            "next_attempt_at": _timestamp(next_at) if next_at is not None else None,
        }
    )
    store.save_delivery(delivery)


def process_due_deliveries(
    *,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
    force: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    target_store = store or get_store()
    settings = get_settings()
    moment = (now or now_utc()).astimezone(UTC)
    processed: list[dict[str, Any]] = []
    deliveries = target_store.list_deliveries()
    for delivery in deliveries:
        if len(processed) >= limit:
            break
        if delivery["status"] == "sent":
            continue
        if int(delivery.get("attempts", 0)) >= int(delivery.get("max_attempts", 10)):
            continue
        created = parse_iso_safe(delivery.get("created_at"), fallback=moment)
        window_end = created + timedelta(hours=max(0.0, settings.alert_delivery_window_hours))
        if moment > window_end:
            continue
        next_attempt = delivery.get("next_attempt_at")
        due = force or next_attempt is None
        if not due and next_attempt is not None:
            due = parse_iso_safe(next_attempt, fallback=moment) <= moment
        if not due:
            continue
        processed.append(
            attempt_delivery(delivery["id"], store=target_store, now=moment, settings=settings)
        )
    return processed


def list_deliveries(
    *,
    alert_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    store: GovernanceStore | None = None,
) -> list[dict[str, Any]]:
    return (store or get_store()).list_deliveries(alert_id=alert_id, status=status, limit=limit)


# ── Test send ───────────────────────────────────────────────────────────────


def test_send(
    actor_id: str,
    *,
    kind: str | None = None,
    to: str | None = None,
    webhook_url: str | None = None,
    channel_id: str | None = None,
    store: GovernanceStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    target_store = store or get_store()
    settings = get_settings()
    moment = (now or now_utc()).astimezone(UTC)
    config: dict[str, Any] = {}
    if channel_id is not None:
        channel = _find_channel(channel_id, target_store, settings)
        if channel is None:
            raise GatewayError("alert channel not found", code="not_found")
        norm_kind = channel["kind"]
        config = dict(channel.get("config") or {})
    else:
        if not kind:
            raise InvalidRequestError("kind or channel_id is required")
        norm_kind = _normalize_channel_kind(kind)
    rate_key = (actor_id, norm_kind)
    cooldown = max(0.0, float(settings.alert_test_send_cooldown_seconds))
    with _test_send_lock:
        last = _test_send_times.get(rate_key)
        if last is not None:
            elapsed = (moment - last).total_seconds()
            if elapsed < cooldown:
                retry_after = max(1.0, cooldown - elapsed)
                raise RateLimitedError(
                    "test send rate limit exceeded",
                    retry_after_s=retry_after,
                    extra_headers={
                        "x-og-limit-scope": "test_send",
                        "x-og-limit-kind": "test_send",
                    },
                    limit={"scope": "test_send", "window": "cooldown"},
                )
        _test_send_times[rate_key] = moment
    subject = "OpenGateway alert test send"
    body = f"This is a test alert delivery from OpenGateway ({norm_kind})."
    if norm_kind == "email":
        recipients: list[str] = []
        if to:
            recipients.extend(part.strip() for part in to.split(",") if part.strip())
        if not recipients:
            raw_to = config.get("to")
            if isinstance(raw_to, str):
                recipients.extend(part.strip() for part in raw_to.split(",") if part.strip())
            elif isinstance(raw_to, list):
                recipients.extend(str(item) for item in raw_to if item)
        if not recipients and settings.alert_email_to:
            recipients.extend(
                part.strip() for part in settings.alert_email_to.split(",") if part.strip()
            )
        if not recipients:
            raise InvalidRequestError("email test send requires a recipient")
        try:
            for recipient in recipients:
                _send_email(
                    settings=settings,
                    recipient=recipient,
                    subject=subject,
                    body=body,
                    sender=config.get("from"),
                )
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(
                "test delivery failed: " + scrub_secrets(f"{type(exc).__name__}: {exc}", config),
                code="upstream_error",
            ) from exc
        return {
            "sent": True,
            "kind": norm_kind,
            "recipients": recipients,
        }
    if norm_kind == "slack":
        url = webhook_url or config.get("webhook_url") or settings.slack_webhook_url
        if not url:
            raise InvalidRequestError("slack test send requires a webhook_url")
        try:
            _send_slack_webhook(str(url), f"*{subject}*\n{body}", settings)
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(
                "test delivery failed: "
                + scrub_secrets(f"{type(exc).__name__}: {exc}", {"webhook_url": str(url)}),
                code="upstream_error",
            ) from exc
        return {"sent": True, "kind": norm_kind, "recipients": ["slack-webhook"]}
    token = config.get("bot_token") or settings.slack_bot_token
    slack_channel = config.get("channel") or settings.slack_channel
    if not token or not slack_channel:
        raise InvalidRequestError("slack_app test send requires bot_token and channel")
    try:
        _send_slack_app(str(token), str(slack_channel), f"*{subject}*\n{body}", settings)
    except GatewayError:
        raise
    except Exception as exc:
        raise GatewayError(
            "test delivery failed: "
            + scrub_secrets(f"{type(exc).__name__}: {exc}", {"bot_token": str(token)}),
            code="upstream_error",
        ) from exc
    return {"sent": True, "kind": norm_kind, "recipients": [str(slack_channel)]}


def alert_delivery_status(store: GovernanceStore | None = None) -> dict[str, Any]:
    deliveries = (store or get_store()).list_deliveries()
    return {
        "total": len(deliveries),
        "pending": sum(1 for item in deliveries if item["status"] == "pending"),
        "sent": sum(1 for item in deliveries if item["status"] == "sent"),
        "failed": sum(1 for item in deliveries if item["status"] == "failed"),
    }


def worker_tick(
    *, store: GovernanceStore | None = None, now: datetime | None = None
) -> dict[str, Any]:
    target_store = store or get_store()
    moment = (now or now_utc()).astimezone(UTC)
    created = evaluate_alerts(store=target_store, now=moment)
    processed = process_due_deliveries(store=target_store, now=moment)
    return {"alerts_created": len(created), "deliveries_processed": len(processed)}
