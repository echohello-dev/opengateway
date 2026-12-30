"""Control-plane service: workspaces, users, roles, keys and review flow.

ADR-009 / issues #138 and #139. Mutations run under a process-wide lock and
are committed by the store inside a transaction (row lock in Postgres,
``BEGIN IMMEDIATE`` in SQLite) so concurrent replicas cannot lose updates.
Each mutation loads the latest state, validates and optionally gates on a
deterministic review digest, then saves atomically and appends an audit event.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import secrets
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import yaml  # type: ignore[import-untyped]

from opengateway.config import Settings, get_settings
from opengateway.control_plane import oidc
from opengateway.control_plane.constants import (
    ADMIN_KEY_PRESETS,
    KEY_KINDS,
    KEY_STATUSES,
    ORG_ROLE_SCOPES,
    ORG_ROLES,
    REMEDIATION_CLAMP_DAYS,
    SCOPES,
    WORKSPACE_PURPOSES,
    WORKSPACE_ROLE_ALIASES,
    WORKSPACE_ROLE_SCOPES,
    WORKSPACE_ROLES,
)
from opengateway.control_plane.errors import (
    ControlPlaneNotFoundError,
    ControlPlaneValidationError,
)
from opengateway.control_plane.principal import AdminPrincipal
from opengateway.control_plane.store import (
    ControlPlaneStore,
    control_plane_store_from_settings,
)
from opengateway.errors import (
    EmailTakenError,
    InvalidApiKeyError,
    KeyDisabledError,
    KeyExpiredError,
    ManagedByScimError,
    PermissionDeniedError,
    RateLimitedError,
    ReviewRequiredError,
    SessionRequiredError,
    SsoRequiredError,
)
from opengateway.key_hashes import (
    constant_time_equals,
    fingerprint_secret,
    hash_secret,
    secret_hash_candidates,
)
from opengateway.keys import generate_key
from opengateway.secure_storage import open_text, seal_text

_STATE_LOCK = threading.RLock()
_DEVICE_RATE_LOCK = threading.Lock()
_DEVICE_CREATE_WINDOW_SECONDS = 60.0
_DEVICE_CREATE_MAX_PER_WINDOW = 20
_DEVICE_POLL_LAST: dict[str, float] = {}
_DEVICE_CREATE_TIMES: dict[str, list[float]] = {}


def reset_device_rate_limits() -> None:
    """Reset in-memory device login rate limiters (used by tests)."""
    with _DEVICE_RATE_LOCK:
        _DEVICE_POLL_LAST.clear()
        _DEVICE_CREATE_TIMES.clear()


_POLICY_FIELDS = (
    "model_allowlist",
    "provider_allowlist",
    "max_budget",
    "max_cost_usd",
    "rpm_limit",
    "tpm_limit",
    "max_key_lifetime_days",
)
_LIMIT_FIELDS = ("rpm_limit", "tpm_limit")
_BUDGET_FIELDS = ("max_budget", "max_cost_usd")
DEVICE_CODE_TTL_SECONDS = 600
DEVICE_POLL_INTERVAL_SECONDS = 2.0
DEVICE_APPROVED_TTL_SECONDS = 300
DEVICE_ADMIN_KEY_TTL_DAYS = 30
_DEVICE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


# ── Time and hashing helpers ────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str, field: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ControlPlaneValidationError(f"{field} must be an ISO-8601 timestamp")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ControlPlaneValidationError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalise_timestamp(value: str | None, field: str = "expires_at") -> str | None:
    if value is None:
        return None
    return _iso(_parse_timestamp(value, field))


def _hash_secret(secret: str, settings: Settings | None = None) -> str:
    return hash_secret(secret, settings)


def _fingerprint(secret: str, settings: Settings | None = None) -> str:
    return fingerprint_secret(secret, settings)


def _resolve_grace_seconds(value: Any, settings: Settings) -> int:
    if value is None:
        value = int(getattr(settings, "key_rotation_grace_seconds", 86400))
    if isinstance(value, bool) or not isinstance(value, int):
        raise ControlPlaneValidationError("grace_seconds must be an integer")
    max_grace = int(getattr(settings, "key_rotation_max_grace_seconds", 7 * 86400))
    if value < 0:
        raise ControlPlaneValidationError("grace_seconds must be non-negative")
    if value > max_grace:
        raise ControlPlaneValidationError(f"grace_seconds must be at most {max_grace} seconds")
    return int(value)


def _prune_previous_hashes(record: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    entries = record.get("previous_hashes")
    active: list[dict[str, Any]] = []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hash"), str):
                continue
            expires = entry.get("expires_at")
            if expires is None:
                continue
            try:
                if _parse_timestamp(str(expires)) <= now:
                    continue
            except ControlPlaneValidationError:
                continue
            active.append(dict(entry))
    record["previous_hashes"] = active
    return active


def _active_previous_hashes(record: dict[str, Any], now: datetime) -> list[str]:
    hashes: list[str] = []
    entries = record.get("previous_hashes")
    if not isinstance(entries, list):
        return hashes
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        value = entry.get("hash")
        if not isinstance(value, str):
            continue
        expires = entry.get("expires_at")
        try:
            if expires is not None and _parse_timestamp(str(expires)) <= now:
                continue
        except ControlPlaneValidationError:
            continue
        hashes.append(value)
    return hashes


def _add_previous_hash(
    record: dict[str, Any],
    old_hash: str,
    now: datetime,
    grace_seconds: int,
) -> None:
    if grace_seconds <= 0:
        record["previous_hashes"] = []
        return
    active = _prune_previous_hashes(record, now)
    active = [entry for entry in active if entry.get("hash") != old_hash]
    active.append(
        {
            "hash": old_hash,
            "created_at": _iso(now),
            "expires_at": _iso(now + timedelta(seconds=grace_seconds)),
        }
    )
    record["previous_hashes"] = active


def _grace_expires_at(record: dict[str, Any], now: datetime) -> str | None:
    entries = record.get("previous_hashes")
    if not isinstance(entries, list):
        return None
    latest: datetime | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        expires = entry.get("expires_at")
        if expires is None:
            continue
        try:
            parsed = _parse_timestamp(str(expires))
        except ControlPlaneValidationError:
            continue
        if parsed <= now:
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return _iso(latest) if latest is not None else None


def _match_record_hash(
    records: Iterable[dict[str, Any]],
    field: str,
    candidates: list[str],
    now: datetime,
    *,
    include_grace: bool = False,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    for record in records:
        stored = record.get(field)
        if isinstance(stored, str):
            for candidate in candidates:
                if constant_time_equals(stored, candidate):
                    return record, candidate, False
        if include_grace:
            for previous in _active_previous_hashes(record, now):
                for candidate in candidates:
                    if constant_time_equals(previous, candidate):
                        return record, candidate, True
    return None, None, False


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode()).hexdigest()


def _encode_cursor(offset: int) -> str:
    raw = json.dumps({"offset": int(offset)}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> int:
    if cursor is None or cursor == "":
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode())
        payload = json.loads(decoded)
    except (binascii.Error, ValueError, json.JSONDecodeError) as exc:
        raise ControlPlaneValidationError("invalid cursor") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("offset"), int):
        raise ControlPlaneValidationError("invalid cursor")
    offset = int(payload["offset"])
    if offset < 0:
        raise ControlPlaneValidationError("invalid cursor")
    return offset


def _paginate(
    items: list[dict[str, Any]],
    *,
    cursor: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], str | None]:
    if limit < 1 or limit > 200:
        raise ControlPlaneValidationError("limit must be between 1 and 200")
    offset = _decode_cursor(cursor)
    page = items[offset : offset + limit]
    next_offset = offset + len(page)
    next_cursor = _encode_cursor(next_offset) if next_offset < len(items) else None
    return page, next_cursor


# ── Value validation helpers ────────────────────────────────────────────────


def _string(value: Any, field: str, *, min_length: int = 1, max_length: int = 256) -> str:
    if not isinstance(value, str):
        raise ControlPlaneValidationError(f"{field} must be a string")
    cleaned = value.strip()
    if len(cleaned) < min_length:
        raise ControlPlaneValidationError(f"{field} must not be empty")
    if len(cleaned) > max_length:
        raise ControlPlaneValidationError(f"{field} is too long")
    return cleaned


def _optional_number(value: Any, field: str, *, integer: bool = False) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ControlPlaneValidationError(f"{field} must be a number")
    if value < 0:
        raise ControlPlaneValidationError(f"{field} must be >= 0")
    if integer:
        if isinstance(value, float) and not value.is_integer():
            raise ControlPlaneValidationError(f"{field} must be an integer")
        return int(value)
    return float(value)


def _optional_timestamp(value: Any, field: str = "expires_at") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ControlPlaneValidationError(f"{field} must be an ISO-8601 timestamp")
    return _normalise_timestamp(value, field)


def _allowlist(value: Any, field: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ControlPlaneValidationError(f"{field} must be a list of strings or null")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ControlPlaneValidationError(f"{field} entries must be non-empty strings")
        entry = item.strip()
        if entry not in cleaned:
            cleaned.append(entry)
    return sorted(cleaned)


def _intersect_allowlists(a: list[str] | None, b: list[str] | None) -> list[str] | None:
    if a is None:
        return list(b) if b is not None else None
    if b is None:
        return list(a)
    return sorted(set(a) & set(b))


def _tightest(current: int | float | None, incoming: int | float | None) -> int | float | None:
    if incoming is None:
        return current
    if current is None:
        return incoming
    return min(current, incoming)


def _is_lowering(old: Any, new: Any) -> bool:
    """True when a limit/budget change removes or reduces an allowance."""
    if old is None:
        return new is not None
    if new is None:
        return False
    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return new < old
    return False


def _is_allowed_time_shortened(old: str | None, new: str | None) -> bool:
    if new is None:
        return False
    if old is None:
        return True
    return _parse_timestamp(new) < _parse_timestamp(old)


def _known_providers() -> list[str]:
    try:
        from opengateway.catalogue import build_catalogue

        catalogue = build_catalogue(get_settings())
        return sorted(catalogue.providers)
    except Exception:
        return []


# ── Service ─────────────────────────────────────────────────────────────────


class ControlPlaneService:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        store: ControlPlaneStore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.store = store or control_plane_store_from_settings(self.settings)

    # ── State plumbing ───────────────────────────────────────────────────

    def _load(self) -> dict[str, Any]:
        from opengateway.control_plane.store import normalise_state

        return self.store.load() or normalise_state(None)

    def _atomic(
        self,
        mutate: Any,
    ) -> dict[str, Any]:
        with _STATE_LOCK:
            # The store applies the mutation inside a transaction so other
            # replicas serialise against the latest committed state instead
            # of overwriting each other with stale whole-document snapshots.
            return cast(dict[str, Any], self.store.update(mutate))

    def _now_iso(self) -> str:
        return _iso(_now())

    def _secret_hash(self, secret: str) -> str:
        return _hash_secret(secret, self.settings)

    def _secret_fingerprint(self, secret: str) -> str:
        return _fingerprint(secret, self.settings)

    def _secret_candidates(self, secret: str) -> list[str]:
        return secret_hash_candidates(secret, self.settings)

    def _actor_dict(self, actor: AdminPrincipal) -> dict[str, Any]:
        return actor.to_actor()

    def _audit(
        self,
        state: dict[str, Any],
        actor: AdminPrincipal | None,
        action: str,
        target_type: str,
        target_id: Any,
        *,
        details: dict[str, Any] | None = None,
        review_digest: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        details_dict = details or {}
        resolved_workspace = workspace_id or (
            details_dict.get("workspace_id") if isinstance(details_dict, dict) else None
        )
        target_key = str(target_id) if target_id is not None else ""
        if not resolved_workspace:
            if target_type == "workspace":
                resolved_workspace = target_key or None
            elif target_type == "api_key":
                resolved_workspace = state.get("keys", {}).get(target_key, {}).get("workspace_id")
            elif target_type == "admin_key":
                resolved_workspace = (
                    state.get("admin_keys", {}).get(target_key, {}).get("workspace_id")
                )
            elif target_type == "role_assignment":
                resolved_workspace = (
                    state.get("role_assignments", {}).get(target_key, {}).get("workspace_id")
                )
            elif target_type == "invite":
                resolved_workspace = (
                    state.get("invites", {}).get(target_key, {}).get("workspace_id")
                )
        entry = {
            "id": _new_id("aud"),
            "timestamp": self._now_iso(),
            "action": action,
            "target_type": target_type,
            "target_id": target_key or None,
            "workspace_id": resolved_workspace or None,
            "actor": actor.to_actor()
            if actor is not None
            else {"kind": "system", "id": "system", "label": "system", "session": False},
            "details": details_dict,
            "review_digest": review_digest,
        }
        audit = state.setdefault("audit", [])
        audit.append(entry)
        if len(audit) > 10000:
            del audit[: len(audit) - 10000]

    # ── Authorisation helpers ────────────────────────────────────────────

    def active_org_roles(
        self,
        state: dict[str, Any],
        user_id: str,
        *,
        now: datetime | None = None,
    ) -> set[str]:
        now = now or _now()
        roles: set[str] = set()
        for assignment in state.get("role_assignments", {}).values():
            if assignment.get("user_id") != user_id:
                continue
            if assignment.get("scope") != "org":
                continue
            if not _assignment_active(assignment, now):
                continue
            roles.add(str(assignment["role"]))
        return roles

    def active_workspace_roles(
        self,
        state: dict[str, Any],
        user_id: str,
        workspace_id: str,
        *,
        now: datetime | None = None,
    ) -> set[str]:
        now = now or _now()
        roles: set[str] = set()
        for assignment in state.get("role_assignments", {}).values():
            if assignment.get("user_id") != user_id:
                continue
            if assignment.get("scope") != "workspace":
                continue
            if assignment.get("workspace_id") != workspace_id:
                continue
            if not _assignment_active(assignment, now):
                continue
            roles.add(str(assignment["role"]))
        return roles

    def session_scopes(
        self,
        state: dict[str, Any],
        user_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[frozenset[str], frozenset[str], dict[str, frozenset[str]]]:
        now = now or _now()
        org_roles = self.active_org_roles(state, user_id, now=now)
        scopes: set[str] = set()
        for role in org_roles:
            scopes.update(ORG_ROLE_SCOPES.get(role, frozenset()))
        workspace_scopes: dict[str, frozenset[str]] = {}
        for assignment in state.get("role_assignments", {}).values():
            if assignment.get("user_id") != user_id or assignment.get("scope") != "workspace":
                continue
            if not _assignment_active(assignment, now):
                continue
            workspace_id = str(assignment.get("workspace_id"))
            role_scopes = WORKSPACE_ROLE_SCOPES.get(str(assignment.get("role")), frozenset())
            workspace_scopes[workspace_id] = (
                workspace_scopes.get(workspace_id, frozenset()) | role_scopes
            )
            scopes.update(role_scopes)
        return frozenset(scopes), frozenset(org_roles), workspace_scopes

    def authorization_active_roles(
        self, principal: AdminPrincipal
    ) -> tuple[frozenset[str], frozenset[str], dict[str, frozenset[str]]]:
        """Recompute session roles at request time so expiry takes effect."""
        if not principal.session or not principal.user_id:
            return (
                principal.scopes,
                principal.org_roles,
                {},
            )
        with _STATE_LOCK:
            state = self._load()
        user = state.get("users", {}).get(principal.user_id)
        if user is None or user.get("status") != "active":
            return frozenset(), frozenset(), {}
        return self.session_scopes(state, principal.user_id)

    def authorize_scope(
        self,
        principal: AdminPrincipal,
        scope: str,
        *,
        workspace_id: str | None = None,
    ) -> None:
        scopes, org_roles, workspace_scopes = self.authorization_active_roles(principal)
        if scope not in scopes:
            raise PermissionDeniedError(f"missing permission: {scope}")
        if principal.kind in {"root", "legacy_admin"}:
            return
        if principal.kind == "admin_key":
            if (
                principal.workspace_id is not None
                and workspace_id is not None
                and principal.workspace_id != workspace_id
            ):
                raise PermissionDeniedError("admin key is scoped to another workspace")
            return
        # Dashboard sessions: org owner/admin act org-wide; other sessions
        # only reach workspaces where they hold an active workspace role.
        if org_roles & {"owner", "admin"}:
            return
        if workspace_id is None:
            return
        if scope in workspace_scopes.get(workspace_id, frozenset()):
            return
        raise PermissionDeniedError("role does not grant access to this workspace")

    def require_dashboard_session(
        self,
        principal: AdminPrincipal,
        *,
        require_org_admin: bool = True,
        workspace_id: str | None = None,
    ) -> None:
        if not principal.session:
            raise SessionRequiredError(
                "a signed-in dashboard session is required for this sensitive change"
            )
        scopes, org_roles, workspace_scopes = self.authorization_active_roles(principal)
        if require_org_admin:
            if not (org_roles & {"owner", "admin"}):
                raise PermissionDeniedError("organisation owner or admin role required")
            return
        if org_roles & {"owner", "admin"}:
            return
        if workspace_id and workspace_scopes.get(workspace_id):
            return
        raise PermissionDeniedError("organisation owner or admin role required")

    def authorize_workspace(self, principal: AdminPrincipal, workspace_id: str, scope: str) -> None:
        self.authorize_scope(principal, scope, workspace_id=workspace_id)

    def require_org_scope(self, principal: AdminPrincipal) -> None:
        """Require an organisation-wide principal (owner/admin/root/org key).

        Workspace-scoped admin keys and workspace-only dashboard sessions are
        rejected with ``permission_denied``.
        """
        if self.accessible_workspace_ids(principal) is not None:
            raise PermissionDeniedError("organisation owner or admin role required")

    def require_org_admin_authority(self, principal: AdminPrincipal) -> None:
        """Require root/legacy admin or an active org owner/admin session."""
        if principal.kind in {"root", "legacy_admin"}:
            return
        if principal.session:
            self.require_dashboard_session(principal, require_org_admin=True)
            return
        raise SessionRequiredError(
            "a signed-in dashboard session with organisation owner or admin role is required"
        )

    def current_org_id(self) -> str | None:
        """Return the configured organisation id."""
        with _STATE_LOCK:
            state = self._load()
        org = state.get("org") or {}
        org_id = org.get("id")
        return str(org_id) if org_id else None

    def accessible_workspace_ids(self, principal: AdminPrincipal) -> set[str] | None:
        """Workspace ids the principal may reach; ``None`` means org-wide."""
        if principal.kind in {"root", "legacy_admin"}:
            return None
        if principal.workspace_id:
            return {str(principal.workspace_id)}
        if not principal.session or not principal.user_id:
            return None
        _scopes, org_roles, workspace_scopes = self.authorization_active_roles(principal)
        if org_roles & {"owner", "admin"}:
            return None
        return set(workspace_scopes)

    def principal_context(self, principal: AdminPrincipal) -> dict[str, Any]:
        """Dashboard session context: roles, scopes and accessible workspaces."""
        with _STATE_LOCK:
            state = self._load()
            now = _now()
            user = (
                state.get("users", {}).get(principal.user_id)
                if principal.session and principal.user_id
                else None
            )
            org_roles = set(principal.org_roles)
            scopes = set(principal.scopes)
            workspace_roles: dict[str, list[str]] = {}
            if principal.session and principal.user_id:
                if user is None or user.get("status") != "active":
                    org_roles = set()
                    scopes = set()
                else:
                    scopes_frozen, org_roles_frozen, _workspace_scopes = self.session_scopes(
                        state, principal.user_id, now=now
                    )
                    scopes = set(scopes_frozen)
                    org_roles = set(org_roles_frozen)
                    for assignment in state.get("role_assignments", {}).values():
                        if assignment.get("user_id") != principal.user_id:
                            continue
                        if assignment.get("scope") != "workspace":
                            continue
                        if not _assignment_active(assignment, now):
                            continue
                        workspace_id = str(assignment.get("workspace_id"))
                        role = str(assignment.get("role"))
                        roles = workspace_roles.setdefault(workspace_id, [])
                        if role not in roles:
                            roles.append(role)
            if principal.kind in {"root", "legacy_admin"}:
                allowed: set[str] | None = None
            elif principal.workspace_id:
                allowed = {str(principal.workspace_id)}
            elif (
                not principal.session
                or not principal.user_id
                or bool(org_roles & {"owner", "admin"})
            ):
                allowed = None
            else:
                allowed = set(workspace_roles)
            workspaces = [
                dict(workspace)
                for workspace in state.get("workspaces", {}).values()
                if allowed is None or workspace.get("id") in allowed
            ]
            workspaces.sort(
                key=lambda item: (str(item.get("name") or ""), str(item.get("id") or ""))
            )
            return {
                "principal": {
                    "kind": principal.kind,
                    "id": principal.id,
                    "label": principal.label,
                    "session": principal.session,
                    "preset": principal.preset,
                    "workspace_id": principal.workspace_id,
                    "user_id": principal.user_id,
                    "scopes": sorted(scopes),
                    "org_roles": sorted(org_roles),
                    "workspace_roles": {
                        key: sorted(value) for key, value in sorted(workspace_roles.items())
                    },
                },
                "user": dict(user) if user is not None else None,
                "workspaces": workspaces,
                "org_wide": allowed is None,
            }

    # ── Lookup helpers for gateway auth ──────────────────────────────────

    def _upgrade_stored_hash(
        self,
        collection: str,
        field: str,
        record_id: str,
        old_hash: str,
        new_hash: str,
    ) -> None:
        if old_hash == new_hash:
            return

        def _mutate(state_doc: dict[str, Any]) -> bool:
            record = state_doc.get(collection, {}).get(record_id)
            if not isinstance(record, dict) or record.get(field) != old_hash:
                return False
            record[field] = new_hash
            record["hash_updated_at"] = self._now_iso()
            return True

        try:
            self._atomic(_mutate)
        except Exception:
            # A best-effort upgrade must never fail authentication.
            return

    def lookup_inference_key(self, key_hash: str) -> dict[str, Any] | None:
        return self._lookup_inference_candidates([key_hash], primary_hash=None)

    def lookup_inference_token(self, token: str) -> dict[str, Any] | None:
        candidates = self._secret_candidates(token)
        return self._lookup_inference_candidates(candidates, primary_hash=candidates[0])

    def _lookup_inference_candidates(
        self,
        candidates: list[str],
        *,
        primary_hash: str | None,
    ) -> dict[str, Any] | None:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            key, matched, matched_grace = _match_record_hash(
                state.get("keys", {}).values(),
                "key_hash",
                candidates,
                now,
                include_grace=True,
            )
        if key is None:
            return None
        if (
            primary_hash is not None
            and not matched_grace
            and matched is not None
            and matched != primary_hash
        ):
            self._upgrade_stored_hash(
                "keys",
                "key_hash",
                str(key.get("id")),
                str(key.get("key_hash") or ""),
                primary_hash,
            )
        status = _key_effective_status(key, now)
        if status == "revoked":
            raise InvalidApiKeyError("invalid virtual key")
        if status == "expired":
            raise KeyExpiredError("key has expired")
        if status == "disabled":
            raise KeyDisabledError("key is disabled")
        workspace_id = key.get("workspace_id")
        workspace = state.get("workspaces", {}).get(workspace_id)
        if workspace is None:
            raise InvalidApiKeyError("invalid virtual key")
        if workspace.get("status") == "archived":
            raise KeyDisabledError("workspace is archived")
        if key.get("kind") == "personal":
            owner_id = key.get("owner_user_id")
            user = state.get("users", {}).get(owner_id)
            if user is None or user.get("status") != "active":
                raise KeyDisabledError("personal key owner is not active")
            roles = self.active_workspace_roles(state, str(owner_id), str(workspace_id), now=now)
            if not roles:
                raise KeyDisabledError("personal key owner no longer has an active workspace role")
        policy = workspace.get("policy") or {}
        models = _intersect_allowlists(key.get("models"), policy.get("model_allowlist"))
        owner_id = key.get("owner_user_id")
        user = state.get("users", {}).get(owner_id) if owner_id else None
        org_id = (state.get("org") or {}).get("id")
        role: str | None = None
        groups: list[str] = []
        if user is not None:
            raw_groups = user.get("groups")
            if isinstance(raw_groups, list):
                groups = [str(item) for item in raw_groups]
            org_roles = self.active_org_roles(state, str(owner_id), now=now)
            if "owner" in org_roles:
                role = "owner"
            elif "admin" in org_roles:
                role = "admin"
            elif "viewer" in org_roles:
                role = "viewer"
            else:
                workspace_roles = self.active_workspace_roles(
                    state, str(owner_id), str(workspace_id), now=now
                )
                for candidate in (
                    "workspace_admin",
                    "workspace_developer",
                    "workspace_viewer",
                ):
                    if candidate in workspace_roles:
                        role = candidate
                        break
                if role is None and "member" in org_roles:
                    role = "member"
        return {
            "key_id": key["id"],
            "name": key.get("name") or "",
            "is_admin": False,
            "models": models,
            "max_budget": _tightest(key.get("max_budget"), policy.get("max_budget")),
            "budget_used": float(key.get("budget_used") or 0.0),
            "max_cost_usd": _tightest(key.get("max_cost_usd"), policy.get("max_cost_usd")),
            "tpm_limit": _tightest_int(key.get("tpm_limit"), policy.get("tpm_limit")),
            "rpm_limit": _tightest_int(key.get("rpm_limit"), policy.get("rpm_limit")),
            "workspace_id": workspace_id,
            "org_id": org_id,
            "user_id": owner_id,
            "groups": groups,
            "role": role,
            "kind": key.get("kind"),
            "status": status,
        }

    def effective_workspace_policy(self, workspace_id: str | None) -> dict[str, Any] | None:
        if not workspace_id:
            return None
        with _STATE_LOCK:
            state = self._load()
        workspace = state.get("workspaces", {}).get(workspace_id)
        if workspace is None:
            return None
        return {
            "status": workspace.get("status"),
            "policy": dict(workspace.get("policy") or {}),
        }

    def workspace_block_reason(self, workspace_id: str | None) -> str | None:
        if not workspace_id:
            return None
        info = self.effective_workspace_policy(workspace_id)
        if info is None:
            return "not_found"
        status = info.get("status")
        if status == "paused":
            return "paused"
        if status == "archived":
            return "archived"
        return None

    def record_key_usage(self, key_id: str, total_tokens: int) -> None:
        if total_tokens <= 0:
            return
        try:

            def _mutate(state: dict[str, Any]) -> None:
                key = state.get("keys", {}).get(key_id)
                if key is not None:
                    key["budget_used"] = float(key.get("budget_used") or 0.0) + float(total_tokens)

            self._atomic(_mutate)
        except Exception:
            return

    # ── Review helpers ───────────────────────────────────────────────────

    def _review_response(
        self,
        *,
        operation: str,
        target: dict[str, Any],
        changes: list[dict[str, Any]],
        providers_narrowed: list[str] | None = None,
        keys_losing_models: list[dict[str, Any]] | None = None,
        keys_suspended: list[dict[str, Any]] | None = None,
        limits_lowered: list[dict[str, Any]] | None = None,
        budgets_lowered: list[dict[str, Any]] | None = None,
        non_compliant_keys: list[dict[str, Any]] | None = None,
        remediation: dict[str, Any] | None = None,
        remediation_options: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], str, bool]:
        payload: dict[str, Any] = {
            "operation": operation,
            "target": target,
            "changes": changes,
            "providers_narrowed": sorted(providers_narrowed or []),
            "keys_losing_models": sorted(
                keys_losing_models or [], key=lambda item: str(item.get("key_id"))
            ),
            "keys_suspended": sorted(
                keys_suspended or [], key=lambda item: str(item.get("key_id"))
            ),
            "limits_lowered": limits_lowered or [],
            "budgets_lowered": budgets_lowered or [],
            "non_compliant_keys": sorted(
                non_compliant_keys or [], key=lambda item: str(item.get("key_id"))
            ),
            "remediation": remediation,
            "remediation_options": remediation_options or [],
        }
        digest = _digest(payload)
        reducing = any(
            (
                payload["providers_narrowed"],
                payload["keys_losing_models"],
                payload["keys_suspended"],
                payload["limits_lowered"],
                payload["budgets_lowered"],
                payload["non_compliant_keys"],
            )
        ) or bool(_has_reducing_change(changes))
        return payload, digest, reducing

    def _enforce_review(
        self,
        review: dict[str, Any],
        digest: str,
        reducing: bool,
        acknowledge: str | None,
    ) -> None:
        if not reducing:
            return
        if acknowledge is None:
            raise ReviewRequiredError(
                "this change removes access and requires review",
                review=review,
                digest=digest,
            )
        if acknowledge != digest:
            raise ReviewRequiredError(
                "review digest is stale or does not match this request; re-request review",
                review=review,
                digest=digest,
            )

    # ── Workspaces ───────────────────────────────────────────────────────

    def create_workspace(
        self,
        actor: AdminPrincipal,
        *,
        slug: str,
        name: str,
        purpose: str = "project",
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.require_org_scope(actor)
        slug = _string(slug, "slug", min_length=2, max_length=64).lower()
        if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in slug):
            raise ControlPlaneValidationError("slug must contain lowercase letters, digits or -")
        if slug.startswith("-") or slug.endswith("-"):
            raise ControlPlaneValidationError("slug must not start or end with -")
        name = _string(name, "name")
        if purpose not in WORKSPACE_PURPOSES:
            raise ControlPlaneValidationError(
                f"purpose must be one of {', '.join(WORKSPACE_PURPOSES)}"
            )
        clean_policy = self._validate_policy(policy or {}, base=_empty_policy())
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            for existing in state["workspaces"].values():
                if existing.get("slug") == slug:
                    raise ControlPlaneValidationError(f"workspace slug already exists: {slug}")
            workspace = {
                "id": _new_id("ws"),
                "slug": slug,
                "name": name,
                "purpose": purpose,
                "status": "active",
                "policy": clean_policy,
                "created_at": now,
                "updated_at": now,
                "paused_at": None,
                "archived_at": None,
                "created_by": actor.id,
            }
            state["workspaces"][workspace["id"]] = workspace
            self._audit(
                state,
                actor,
                "workspace.create",
                "workspace",
                workspace["id"],
                details={"slug": slug, "name": name, "purpose": purpose},
            )
            return dict(workspace)

        return self._atomic(_mutate)

    def list_workspaces(
        self,
        *,
        status: str | None = None,
        purpose: str | None = None,
        slug: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in {"active", "paused", "archived"}:
            raise ControlPlaneValidationError("status filter must be active, paused or archived")
        if purpose is not None and purpose not in WORKSPACE_PURPOSES:
            raise ControlPlaneValidationError("invalid purpose filter")
        with _STATE_LOCK:
            state = self._load()
            items = []
            for workspace in state["workspaces"].values():
                if (
                    allowed_workspace_ids is not None
                    and workspace.get("id") not in allowed_workspace_ids
                ):
                    continue
                if status is not None and workspace.get("status") != status:
                    continue
                if purpose is not None and workspace.get("purpose") != purpose:
                    continue
                if slug is not None and workspace.get("slug") != slug:
                    continue
                items.append(dict(workspace))
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"workspaces": page, "next_cursor": next_cursor}

    def get_workspace(self, workspace_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            workspace = state["workspaces"].get(workspace_id)
        if workspace is None:
            raise ControlPlaneNotFoundError("workspace not found")
        return cast(dict[str, Any], workspace)

    def _require_workspace(self, state: dict[str, Any], workspace_id: str) -> dict[str, Any]:
        workspace = state["workspaces"].get(workspace_id)
        if workspace is None:
            raise ControlPlaneNotFoundError("workspace not found")
        return cast(dict[str, Any], workspace)

    def rename_workspace(
        self, actor: AdminPrincipal, workspace_id: str, *, name: str
    ) -> dict[str, Any]:
        name = _string(name, "name")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            workspace = self._require_workspace(state, workspace_id)
            old = workspace.get("name")
            workspace["name"] = name
            workspace["updated_at"] = self._now_iso()
            self._audit(
                state,
                actor,
                "workspace.rename",
                "workspace",
                workspace_id,
                details={"from": old, "to": name},
            )
            return dict(workspace)

        return self._atomic(_mutate)

    def _workspace_transition(
        self,
        actor: AdminPrincipal,
        workspace_id: str,
        *,
        target_status: str,
        acknowledge: str | None = None,
    ) -> dict[str, Any]:
        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            workspace = self._require_workspace(state, workspace_id)
            current = workspace.get("status")
            if target_status == "paused" and current != "active":
                raise ControlPlaneValidationError("only an active workspace can be paused")
            if target_status == "active" and current not in {"paused", "archived"}:
                raise ControlPlaneValidationError(
                    "only a paused or archived workspace can be resumed/restored"
                )
            if target_status == "archived":
                if current == "archived":
                    raise ControlPlaneValidationError("workspace is already archived")
                live = [
                    key
                    for key in state["keys"].values()
                    if key.get("workspace_id") == workspace_id
                    and _key_effective_status(key, _now()) in {"active", "disabled"}
                ]
                if live:
                    raise ControlPlaneValidationError(
                        "archive requires live keys to be revoked first: "
                        + ", ".join(sorted(str(key["id"]) for key in live))
                    )
            changes = [{"field": "status", "from": current, "to": target_status}]
            keys_suspended: list[dict[str, Any]] = []
            if target_status == "paused":
                keys_suspended = [
                    {"key_id": key["id"], "name": key.get("name")}
                    for key in state["keys"].values()
                    if key.get("workspace_id") == workspace_id
                    and _key_effective_status(key, _now()) == "active"
                ]
            review, digest, reducing = self._review_response(
                operation=f"workspace.{target_status}",
                target={"type": "workspace", "id": workspace_id},
                changes=changes,
                keys_suspended=keys_suspended,
            )
            self._enforce_review(review, digest, reducing, acknowledge)
            now = self._now_iso()
            workspace["status"] = target_status
            workspace["updated_at"] = now
            if target_status == "paused":
                workspace["paused_at"] = now
            elif target_status == "archived":
                workspace["archived_at"] = now
            else:
                workspace["paused_at"] = None
                workspace["archived_at"] = None
            action = {
                "paused": "workspace.pause",
                "active": "workspace.resume" if current == "paused" else "workspace.restore",
                "archived": "workspace.archive",
            }[target_status]
            self._audit(
                state,
                actor,
                action,
                "workspace",
                workspace_id,
                details={"from": current, "to": target_status},
                review_digest=digest if reducing else None,
            )
            result = dict(workspace)
            if reducing:
                result["review_digest"] = digest
            return result

        result = self._atomic(_mutate)
        from opengateway.hotpath import invalidate_hotpath_caches

        invalidate_hotpath_caches()
        return result

    def pause_workspace(
        self, actor: AdminPrincipal, workspace_id: str, *, acknowledge: str | None = None
    ) -> dict[str, Any]:
        return self._workspace_transition(
            actor, workspace_id, target_status="paused", acknowledge=acknowledge
        )

    def resume_workspace(self, actor: AdminPrincipal, workspace_id: str) -> dict[str, Any]:
        return self._workspace_transition(actor, workspace_id, target_status="active")

    def archive_workspace(
        self, actor: AdminPrincipal, workspace_id: str, *, acknowledge: str | None = None
    ) -> dict[str, Any]:
        return self._workspace_transition(
            actor, workspace_id, target_status="archived", acknowledge=acknowledge
        )

    def restore_workspace(self, actor: AdminPrincipal, workspace_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            workspace = state["workspaces"].get(workspace_id)
            if workspace is None:
                raise ControlPlaneNotFoundError("workspace not found")
            if workspace.get("status") != "archived":
                raise ControlPlaneValidationError("only an archived workspace can be restored")
        return self._workspace_transition(actor, workspace_id, target_status="active")

    # ── Policy ───────────────────────────────────────────────────────────

    def _validate_policy(self, changes: dict[str, Any], *, base: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise ControlPlaneValidationError("policy must be an object")
        unknown = set(changes) - set(_POLICY_FIELDS)
        if unknown:
            raise ControlPlaneValidationError(
                f"unknown policy fields: {', '.join(sorted(unknown))}"
            )
        policy = dict(base)
        if "model_allowlist" in changes:
            policy["model_allowlist"] = _allowlist(changes["model_allowlist"], "model_allowlist")
        if "provider_allowlist" in changes:
            policy["provider_allowlist"] = _allowlist(
                changes["provider_allowlist"], "provider_allowlist"
            )
        if "max_budget" in changes:
            policy["max_budget"] = _optional_number(changes["max_budget"], "max_budget")
        if "max_cost_usd" in changes:
            policy["max_cost_usd"] = _optional_number(changes["max_cost_usd"], "max_cost_usd")
        if "rpm_limit" in changes:
            policy["rpm_limit"] = _optional_number(changes["rpm_limit"], "rpm_limit", integer=True)
        if "tpm_limit" in changes:
            policy["tpm_limit"] = _optional_number(changes["tpm_limit"], "tpm_limit", integer=True)
        if "max_key_lifetime_days" in changes:
            lifetime = _optional_number(
                changes["max_key_lifetime_days"], "max_key_lifetime_days", integer=True
            )
            policy["max_key_lifetime_days"] = int(lifetime) if lifetime is not None else None
        return policy

    def get_policy(self, workspace_id: str) -> dict[str, Any]:
        workspace = self.get_workspace(workspace_id)
        return {
            "workspace_id": workspace_id,
            "slug": workspace.get("slug"),
            "policy": dict(workspace.get("policy") or _empty_policy()),
            "updated_at": workspace.get("updated_at"),
        }

    def update_policy(
        self,
        actor: AdminPrincipal,
        workspace_id: str,
        changes: dict[str, Any],
        *,
        acknowledge: str | None = None,
        remediation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        remediation_days = self._validate_remediation(remediation)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            workspace = self._require_workspace(state, workspace_id)
            current = dict(workspace.get("policy") or _empty_policy())
            proposed = self._validate_policy(changes, base=current)
            applied_changes = self._policy_changes(workspace, current, proposed)
            providers_narrowed = self._providers_narrowed(
                current.get("provider_allowlist"), proposed.get("provider_allowlist")
            )
            keys_losing_models = self._keys_losing_models(state, workspace_id, current, proposed)
            limits_lowered, budgets_lowered = self._policy_limit_changes(
                workspace_id, current, proposed
            )
            non_compliant = self._non_compliant_keys(
                state,
                workspace_id,
                proposed.get("max_key_lifetime_days"),
                now=_now(),
            )
            remediation_payload = None
            if remediation_days is not None:
                remediation_payload = {
                    "clamp_key_lifetime_days": remediation_days,
                    "clamped_keys": [
                        {
                            "key_id": item["key_id"],
                            "name": item.get("name"),
                            "current_expires_at": item.get("expires_at"),
                            "new_max_lifetime_days": remediation_days,
                        }
                        for item in non_compliant
                    ],
                }
            remediation_options: list[dict[str, Any]] = []
            if proposed.get("max_key_lifetime_days") is not None and (
                non_compliant
                or _is_lowering(
                    current.get("max_key_lifetime_days"),
                    proposed.get("max_key_lifetime_days"),
                )
            ):
                remediation_options = [
                    {"clamp_key_lifetime_days": days} for days in REMEDIATION_CLAMP_DAYS
                ]
            review, digest, reducing = self._review_response(
                operation="workspace.policy.update",
                target={"type": "workspace", "id": workspace_id},
                changes=applied_changes,
                providers_narrowed=providers_narrowed,
                keys_losing_models=keys_losing_models,
                limits_lowered=limits_lowered,
                budgets_lowered=budgets_lowered,
                non_compliant_keys=non_compliant,
                remediation=remediation_payload,
                remediation_options=remediation_options,
            )
            self._enforce_review(review, digest, reducing, acknowledge)
            now_dt = _now()
            now = _iso(now_dt)
            workspace["policy"] = proposed
            workspace["updated_at"] = now
            applied_remediation = None
            if remediation_days is not None:
                affected_ids = {item["key_id"] for item in non_compliant}
                applied_effects: list[dict[str, Any]] = []
                for key_id in sorted(affected_ids):
                    key = state["keys"].get(key_id)
                    if key is None:
                        continue
                    new_expiry = _iso(now_dt + timedelta(days=remediation_days))
                    old_expiry = key.get("expires_at")
                    if old_expiry is not None:
                        old_dt = _parse_timestamp(old_expiry)
                        if old_dt <= now_dt + timedelta(days=remediation_days):
                            continue
                    key["expires_at"] = new_expiry
                    key["updated_at"] = now
                    applied_effects.append(
                        {
                            "key_id": key_id,
                            "from": old_expiry,
                            "to": new_expiry,
                        }
                    )
                applied_remediation = {
                    "clamp_key_lifetime_days": remediation_days,
                    "effects": applied_effects,
                }
            self._audit(
                state,
                actor,
                "workspace.policy.update",
                "workspace",
                workspace_id,
                details={
                    "changes": applied_changes,
                    "remediation": applied_remediation,
                },
                review_digest=digest if reducing else None,
            )
            result = {
                "workspace_id": workspace_id,
                "slug": workspace.get("slug"),
                "policy": dict(proposed),
                "updated_at": now,
            }
            if reducing:
                result["review_digest"] = digest
            if applied_remediation is not None:
                result["remediation"] = applied_remediation
            return result

        result = self._atomic(_mutate)
        from opengateway.hotpath import invalidate_hotpath_caches

        invalidate_hotpath_caches()
        return result

    def _validate_remediation(self, remediation: dict[str, Any] | None) -> int | None:
        if remediation is None:
            return None
        if not isinstance(remediation, dict):
            raise ControlPlaneValidationError("remediation must be an object")
        unknown = set(remediation) - {"clamp_key_lifetime_days"}
        if unknown:
            raise ControlPlaneValidationError(
                f"unknown remediation fields: {', '.join(sorted(unknown))}"
            )
        days = remediation.get("clamp_key_lifetime_days")
        if days not in REMEDIATION_CLAMP_DAYS:
            raise ControlPlaneValidationError("clamp_key_lifetime_days must be one of 1, 7 or 30")
        return int(days)

    def _policy_changes(
        self, workspace: dict[str, Any], current: dict[str, Any], proposed: dict[str, Any]
    ) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = []
        for field in _POLICY_FIELDS:
            if current.get(field) != proposed.get(field):
                changes.append(
                    {
                        "scope": "workspace",
                        "workspace_id": workspace.get("id"),
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        return changes

    def _providers_narrowed(self, old: list[str] | None, new: list[str] | None) -> list[str]:
        if old is None:
            if new is None:
                return []
            known = _known_providers()
            return sorted(set(known) - set(new)) if known else []
        if new is None:
            return []
        return sorted(set(old) - set(new))

    def _keys_losing_models(
        self,
        state: dict[str, Any],
        workspace_id: str,
        current: dict[str, Any],
        proposed: dict[str, Any],
    ) -> list[dict[str, Any]]:
        old_policy = current.get("model_allowlist")
        new_policy = proposed.get("model_allowlist")
        if old_policy == new_policy:
            return []
        affected: list[dict[str, Any]] = []
        now = _now()
        for key in state["keys"].values():
            if key.get("workspace_id") != workspace_id:
                continue
            if _key_effective_status(key, now) == "revoked":
                continue
            old_effective = _intersect_allowlists(key.get("models"), old_policy)
            new_effective = _intersect_allowlists(key.get("models"), new_policy)
            if old_effective == new_effective:
                continue
            if old_effective is None:
                lost = ["*"]
            else:
                lost = sorted(set(old_effective) - set(new_effective or []))
                if not lost and new_effective is not None:
                    lost = sorted(set(key.get("models") or []) - set(new_effective))
            if not lost:
                lost = ["*"]
            affected.append(
                {
                    "key_id": key["id"],
                    "name": key.get("name"),
                    "lost_models": lost,
                }
            )
        return affected

    def _policy_limit_changes(
        self, workspace_id: str, current: dict[str, Any], proposed: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        limits_lowered: list[dict[str, Any]] = []
        budgets_lowered: list[dict[str, Any]] = []
        for field in _LIMIT_FIELDS:
            if _is_lowering(current.get(field), proposed.get(field)):
                limits_lowered.append(
                    {
                        "scope": "workspace",
                        "workspace_id": workspace_id,
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        if _is_lowering(
            current.get("max_key_lifetime_days"), proposed.get("max_key_lifetime_days")
        ):
            limits_lowered.append(
                {
                    "scope": "workspace",
                    "workspace_id": workspace_id,
                    "field": "max_key_lifetime_days",
                    "from": current.get("max_key_lifetime_days"),
                    "to": proposed.get("max_key_lifetime_days"),
                }
            )
        for field in _BUDGET_FIELDS:
            if _is_lowering(current.get(field), proposed.get(field)):
                budgets_lowered.append(
                    {
                        "scope": "workspace",
                        "workspace_id": workspace_id,
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        return limits_lowered, budgets_lowered

    def _non_compliant_keys(
        self,
        state: dict[str, Any],
        workspace_id: str,
        max_lifetime_days: int | None,
        *,
        now: datetime,
    ) -> list[dict[str, Any]]:
        if max_lifetime_days is None:
            return []
        cutoff = now + timedelta(days=max_lifetime_days)
        result: list[dict[str, Any]] = []
        for key in state["keys"].values():
            if key.get("workspace_id") != workspace_id:
                continue
            if _key_effective_status(key, now) == "revoked":
                continue
            expires_at = key.get("expires_at")
            if expires_at is None:
                result.append(
                    {
                        "key_id": key["id"],
                        "name": key.get("name"),
                        "expires_at": None,
                        "reason": "no_expiry_with_max_key_lifetime",
                    }
                )
                continue
            if _parse_timestamp(expires_at) > cutoff:
                result.append(
                    {
                        "key_id": key["id"],
                        "name": key.get("name"),
                        "expires_at": expires_at,
                        "reason": "expires_after_max_key_lifetime",
                    }
                )
        return result

    # ── Policy export / apply ────────────────────────────────────────────

    def export_policy_yaml(self, workspace_id: str) -> str:
        info = self.get_policy(workspace_id)
        document = {
            "version": 1,
            "workspace": {"id": workspace_id, "slug": info["slug"]},
            "policy": info["policy"],
        }
        return cast(str, yaml.safe_dump(document, sort_keys=True))

    def apply_policy_yaml(
        self,
        actor: AdminPrincipal,
        workspace_id: str,
        content: str,
        *,
        acknowledge: str | None = None,
        remediation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=False, workspace_id=workspace_id)
        try:
            document = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise ControlPlaneValidationError(f"invalid policy YAML: {exc}") from exc
        if not isinstance(document, dict):
            raise ControlPlaneValidationError("policy file must be a YAML mapping")
        workspace_doc = document.get("workspace")
        if not isinstance(workspace_doc, dict) or not workspace_doc.get("slug"):
            raise ControlPlaneValidationError("policy file must include workspace.slug")
        workspace = self.get_workspace(workspace_id)
        if workspace.get("slug") != workspace_doc.get("slug"):
            raise ControlPlaneValidationError("policy file workspace.slug does not match target")
        policy = document.get("policy")
        if not isinstance(policy, dict):
            raise ControlPlaneValidationError("policy file must include a policy mapping")
        return self.update_policy(
            actor,
            workspace_id,
            policy,
            acknowledge=acknowledge,
            remediation=remediation,
        )

    # ── Users and invites ────────────────────────────────────────────────

    def create_user(self, actor: AdminPrincipal, *, email: str, name: str = "") -> dict[str, Any]:
        email = _require_email(email)
        name = name.strip() if isinstance(name, str) else ""
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            for existing in state["users"].values():
                if existing.get("email") == email:
                    raise ControlPlaneValidationError(f"user email already exists: {email}")
            user = {
                "id": _new_id("usr"),
                "email": email,
                "name": name,
                "status": "active",
                "managed_by": "manual",
                "created_at": now,
                "updated_at": now,
            }
            state["users"][user["id"]] = user
            self._audit(state, actor, "user.create", "user", user["id"], details={"email": email})
            return dict(user)

        return self._atomic(_mutate)

    def list_users(
        self,
        *,
        email: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
        self_user_id: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in {"active", "disabled"}:
            raise ControlPlaneValidationError("status filter must be active or disabled")
        with _STATE_LOCK:
            state = self._load()
            visible_user_ids: set[str] | None = None
            if allowed_workspace_ids is not None:
                visible_user_ids = {
                    str(assignment.get("user_id"))
                    for assignment in state.get("role_assignments", {}).values()
                    if assignment.get("workspace_id") in allowed_workspace_ids
                }
                if self_user_id:
                    visible_user_ids.add(self_user_id)
            items = []
            for user in state["users"].values():
                if visible_user_ids is not None and user.get("id") not in visible_user_ids:
                    continue
                if status is not None and user.get("status") != status:
                    continue
                if email is not None and user.get("email") != email.strip().lower():
                    continue
                items.append(dict(user))
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"users": page, "next_cursor": next_cursor}

    def get_user(self, user_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            user = state["users"].get(user_id)
        if user is None:
            raise ControlPlaneNotFoundError("user not found")
        return dict(user)

    def update_user(
        self,
        actor: AdminPrincipal,
        user_id: str,
        *,
        name: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in {"active", "disabled"}:
            raise ControlPlaneValidationError("status must be active or disabled")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = state["users"].get(user_id)
            if user is None:
                raise ControlPlaneNotFoundError("user not found")
            if user.get("managed_by") == "scim":
                raise ManagedByScimError("user is managed by SCIM; update it through the SCIM API")
            changes: dict[str, Any] = {}
            if name is not None:
                cleaned = _string(name, "name")
                if cleaned != user.get("name"):
                    changes["name"] = {"from": user.get("name"), "to": cleaned}
                    user["name"] = cleaned
            if status is not None and status != user.get("status"):
                changes["status"] = {"from": user.get("status"), "to": status}
                user["status"] = status
            user["updated_at"] = self._now_iso()
            self._audit(state, actor, "user.update", "user", user_id, details=changes)
            return dict(user)

        return self._atomic(_mutate)

    def create_invite(
        self,
        actor: AdminPrincipal,
        *,
        email: str,
        name: str = "",
        org_role: str | None = None,
        workspace_id: str | None = None,
        workspace_role: str | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        email = _require_email(email)
        if org_role is not None and org_role not in ORG_ROLES:
            raise ControlPlaneValidationError(f"org role must be one of {', '.join(ORG_ROLES)}")
        if workspace_id is not None and workspace_role is None:
            raise ControlPlaneValidationError("workspace_role is required with workspace_id")
        if workspace_role is not None:
            workspace_role = normalize_workspace_role(workspace_role)
        if org_role is not None:
            self.require_org_admin_authority(actor)
        sensitive = (org_role in {"owner", "admin"}) or (workspace_role == "workspace_admin")
        if sensitive and not (org_role is not None and actor.kind in {"root", "legacy_admin"}):
            self.require_dashboard_session(actor, require_org_admin=True, workspace_id=workspace_id)
        elif sensitive and actor.kind in {"root", "legacy_admin"}:
            # Root remains a break-glass bootstrap credential for org invites,
            # but never bypass the explicit org-admin check above.
            pass
        token = f"inv_{secrets.token_urlsafe(24)}"
        now = self._now_iso()
        expires = _optional_timestamp(expires_at) or _iso(_now() + timedelta(days=7))

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            if workspace_id is not None:
                self._require_workspace(state, workspace_id)
            for existing in state["users"].values():
                if existing.get("email") == email:
                    if existing.get("managed_by") == "scim":
                        raise ManagedByScimError(
                            "email belongs to a SCIM-managed user; manage access through SCIM"
                        )
                    raise EmailTakenError("a user with this email already exists")
            for existing_invite in state["invites"].values():
                if (
                    existing_invite.get("email") == email
                    and _invite_status(existing_invite, _now()) == "pending"
                ):
                    raise EmailTakenError("a pending invite for this email already exists")
            invite = {
                "id": _new_id("inv"),
                "email": email,
                "name": name.strip() if isinstance(name, str) else "",
                "org_role": org_role,
                "workspace_id": workspace_id,
                "workspace_role": workspace_role,
                "token_hash": self._secret_hash(token),
                "status": "pending",
                "created_at": now,
                "expires_at": expires,
                "accepted_at": None,
                "revoked_at": None,
                "created_by": actor.id,
            }
            state["invites"][invite["id"]] = invite
            self._audit(
                state,
                actor,
                "invite.create",
                "invite",
                invite["id"],
                details={
                    "email": email,
                    "org_role": org_role,
                    "workspace_id": workspace_id,
                    "workspace_role": workspace_role,
                },
            )
            result = _public_invite(invite)
            result["token"] = token
            return result

        return self._atomic(_mutate)

    def list_invites(
        self,
        *,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in {"pending", "accepted", "revoked", "expired"}:
            raise ControlPlaneValidationError("invalid invite status filter")
        with _STATE_LOCK:
            state = self._load()
            now = _now()
            items = []
            for invite in state["invites"].values():
                if (
                    allowed_workspace_ids is not None
                    and invite.get("workspace_id") not in allowed_workspace_ids
                ):
                    continue
                computed = _invite_status(invite, now)
                if status is not None and computed != status:
                    continue
                public = _public_invite(invite)
                public["status"] = computed
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"invites": page, "next_cursor": next_cursor}

    def revoke_invite(self, actor: AdminPrincipal, invite_id: str) -> dict[str, Any]:
        allowed = self.accessible_workspace_ids(actor)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            invite = state["invites"].get(invite_id)
            if invite is None:
                raise ControlPlaneNotFoundError("invite not found")
            if allowed is not None:
                workspace_id = invite.get("workspace_id")
                # Scoped principals cannot touch org invites or other
                # workspaces' invites.
                if invite.get("org_role") is not None or workspace_id not in allowed:
                    raise ControlPlaneNotFoundError("invite not found")
            if invite.get("status") != "pending":
                raise ControlPlaneValidationError("only a pending invite can be revoked")
            invite["status"] = "revoked"
            invite["revoked_at"] = self._now_iso()
            self._audit(state, actor, "invite.revoke", "invite", invite_id)
            return _public_invite(invite)

        return self._atomic(_mutate)

    def accept_invite(self, *, token: str, name: str | None = None) -> dict[str, Any]:
        token = _string(token, "token")
        candidates = self._secret_candidates(token)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            now_dt = _now()
            invite, matched, _ = _match_record_hash(
                state["invites"].values(), "token_hash", candidates, now_dt
            )
            if invite is None:
                raise InvalidApiKeyError("invalid invite token")
            if matched is not None and matched != candidates[0]:
                invite["token_hash"] = candidates[0]
            now = _iso(now_dt)
            status = _invite_status(invite, now_dt)
            if status != "pending":
                raise ControlPlaneValidationError(f"invite is not pending: {status}")
            email = invite.get("email")
            user = None
            for candidate in state["users"].values():
                if candidate.get("email") == email:
                    user = candidate
                    break
            if user is not None and user.get("managed_by") == "scim":
                raise ManagedByScimError(
                    "email belongs to a SCIM-managed user; manage access through SCIM"
                )
            if user is None:
                user = {
                    "id": _new_id("usr"),
                    "email": email,
                    "name": (name or invite.get("name") or "").strip(),
                    "status": "active",
                    "managed_by": "manual",
                    "created_at": now,
                    "updated_at": now,
                }
                state["users"][user["id"]] = user
            elif name is not None:
                user["name"] = name.strip()
                user["updated_at"] = now
            created_roles: list[dict[str, Any]] = []
            if invite.get("org_role"):
                created_roles.append(
                    _create_role_record(
                        state,
                        user["id"],
                        role=str(invite["org_role"]),
                        scope="org",
                        workspace_id=None,
                        expires_at=invite.get("expires_at"),
                        created_by=f"invite:{invite['id']}",
                        now=now,
                    )
                )
            if invite.get("workspace_id") and invite.get("workspace_role"):
                created_roles.append(
                    _create_role_record(
                        state,
                        user["id"],
                        role=str(invite["workspace_role"]),
                        scope="workspace",
                        workspace_id=str(invite["workspace_id"]),
                        expires_at=invite.get("expires_at"),
                        created_by=f"invite:{invite['id']}",
                        now=now,
                    )
                )
            invite["status"] = "accepted"
            invite["accepted_at"] = now
            invite["accepted_user_id"] = user["id"]
            self._audit(
                state,
                None,
                "invite.accept",
                "invite",
                invite["id"],
                details={"user_id": user["id"], "email": email},
            )
            return {
                "user": dict(user),
                "role_assignments": created_roles,
                "invite_id": invite["id"],
            }

        return self._atomic(_mutate)

    # ── Role assignments ─────────────────────────────────────────────────

    def assign_role(
        self,
        actor: AdminPrincipal,
        user_id: str,
        *,
        role: str,
        workspace_id: str | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        if workspace_id is None:
            if role not in ORG_ROLES:
                raise ControlPlaneValidationError(f"org role must be one of {', '.join(ORG_ROLES)}")
            scope = "org"
        else:
            role = normalize_workspace_role(role)
            scope = "workspace"
        expires = _optional_timestamp(expires_at)
        sensitive = (scope == "org" and role in {"owner", "admin"}) or (
            scope == "workspace" and role == "workspace_admin"
        )
        if sensitive:
            self.require_dashboard_session(actor, require_org_admin=True, workspace_id=workspace_id)
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            if user_id not in state["users"]:
                raise ControlPlaneNotFoundError("user not found")
            if scope == "workspace":
                assert workspace_id is not None
                self._require_workspace(state, workspace_id)
            for existing in state["role_assignments"].values():
                if not _assignment_active(existing, _now()):
                    continue
                if (
                    existing.get("user_id") == user_id
                    and existing.get("role") == role
                    and existing.get("scope") == scope
                    and existing.get("workspace_id") == workspace_id
                ):
                    raise ControlPlaneValidationError(
                        "user already has this active role assignment"
                    )
            assignment = _create_role_record(
                state,
                user_id,
                role=role,
                scope=scope,
                workspace_id=workspace_id,
                expires_at=expires,
                created_by=actor.id,
                now=now,
            )
            self._audit(
                state,
                actor,
                "role.assign",
                "role_assignment",
                assignment["id"],
                details={
                    "user_id": user_id,
                    "role": role,
                    "scope": scope,
                    "workspace_id": workspace_id,
                    "expires_at": expires,
                },
            )
            return assignment

        return self._atomic(_mutate)

    def list_role_assignments(
        self,
        *,
        user_id: str | None = None,
        workspace_id: str | None = None,
        role: str | None = None,
        scope: str | None = None,
        active: bool | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
        self_user_id: str | None = None,
    ) -> dict[str, Any]:
        if active is not None and not isinstance(active, bool):
            raise ControlPlaneValidationError("active must be a boolean")
        with _STATE_LOCK:
            state = self._load()
            now = _now()
            items = []
            for assignment in state["role_assignments"].values():
                if allowed_workspace_ids is not None:
                    in_scope = assignment.get("workspace_id") in allowed_workspace_ids
                    own_org_role = (
                        bool(self_user_id)
                        and assignment.get("user_id") == self_user_id
                        and assignment.get("workspace_id") is None
                    )
                    if not in_scope and not own_org_role:
                        continue
                if user_id is not None and assignment.get("user_id") != user_id:
                    continue
                if workspace_id is not None and assignment.get("workspace_id") != workspace_id:
                    continue
                if role is not None and assignment.get("role") != role:
                    continue
                if scope is not None and assignment.get("scope") != scope:
                    continue
                is_active = _assignment_active(assignment, now)
                if active is not None and is_active != active:
                    continue
                public = dict(assignment)
                public["active"] = is_active
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"role_assignments": page, "next_cursor": next_cursor}

    def list_user_roles(
        self,
        user_id: str,
        *,
        allowed_workspace_ids: set[str] | None = None,
        self_user_id: str | None = None,
    ) -> dict[str, Any]:
        self.get_user(user_id)
        return self.list_role_assignments(
            user_id=user_id,
            limit=200,
            allowed_workspace_ids=allowed_workspace_ids,
            self_user_id=self_user_id,
        )

    def revoke_role(self, actor: AdminPrincipal, assignment_id: str) -> dict[str, Any]:
        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            assignment = state["role_assignments"].get(assignment_id)
            if assignment is None:
                raise ControlPlaneNotFoundError("role assignment not found")
            if assignment.get("revoked_at") is not None:
                raise ControlPlaneValidationError("role assignment is already revoked")
            if assignment.get("scope") == "workspace":
                workspace_id = assignment.get("workspace_id")
                if workspace_id is not None:
                    self.authorize_workspace(actor, str(workspace_id), "roles:write")
            elif actor.kind in {"session", "admin_key"}:
                allowed = self.accessible_workspace_ids(actor)
                if allowed is not None:
                    raise PermissionDeniedError(
                        "organisation admin role required to revoke organisation roles"
                    )
            if assignment.get("scope") == "org" and assignment.get("role") in {
                "owner",
                "admin",
            }:
                self.require_dashboard_session(actor, require_org_admin=True)
            now = self._now_iso()
            assignment["revoked_at"] = now
            assignment["updated_at"] = now
            self._audit(
                state,
                actor,
                "role.revoke",
                "role_assignment",
                assignment_id,
                details={"user_id": assignment.get("user_id"), "role": assignment.get("role")},
            )
            return dict(assignment)

        return self._atomic(_mutate)

    # ── API keys ─────────────────────────────────────────────────────────

    def create_key(
        self,
        actor: AdminPrincipal,
        workspace_id: str,
        *,
        name: str,
        kind: str = "workspace",
        owner_user_id: str | None = None,
        models: list[str] | None = None,
        expires_at: str | None = None,
        lifetime_days: int | None = None,
        max_budget: float | None = None,
        max_cost_usd: float | None = None,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        auto_rotate: bool = False,
        rotation_interval_days: int | None = None,
    ) -> dict[str, Any]:
        name = _string(name, "name")
        if kind not in KEY_KINDS:
            raise ControlPlaneValidationError(f"kind must be one of {', '.join(KEY_KINDS)}")
        if kind == "workspace" and owner_user_id is not None:
            raise ControlPlaneValidationError("workspace keys cannot have owner_user_id")
        if kind == "personal" and not owner_user_id:
            raise ControlPlaneValidationError("personal keys require owner_user_id")
        if not isinstance(auto_rotate, bool):
            raise ControlPlaneValidationError("auto_rotate must be a boolean")
        if rotation_interval_days is not None and (
            isinstance(rotation_interval_days, bool)
            or not isinstance(rotation_interval_days, int)
            or rotation_interval_days < 1
            or rotation_interval_days > 3650
        ):
            raise ControlPlaneValidationError(
                "rotation_interval_days must be an integer between 1 and 3650"
            )
        if auto_rotate and rotation_interval_days is None:
            rotation_interval_days = 30
        next_rotation_at = (
            _iso(_now() + timedelta(days=rotation_interval_days))
            if auto_rotate and rotation_interval_days is not None
            else None
        )
        clean_models = _allowlist(models, "models")
        expiry = _resolve_expiry(
            expires_at=expires_at,
            lifetime_days=lifetime_days,
            now=_now(),
        )
        limits = {
            "max_budget": _optional_number(max_budget, "max_budget"),
            "max_cost_usd": _optional_number(max_cost_usd, "max_cost_usd"),
            "rpm_limit": _optional_number(rpm_limit, "rpm_limit", integer=True),
            "tpm_limit": _optional_number(tpm_limit, "tpm_limit", integer=True),
        }
        secret = generate_key()
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            workspace = self._require_workspace(state, workspace_id)
            if workspace.get("status") == "archived":
                raise ControlPlaneValidationError("cannot create keys in an archived workspace")
            if owner_user_id is not None and owner_user_id not in state["users"]:
                raise ControlPlaneNotFoundError("user not found")
            policy = workspace.get("policy") or {}
            max_days = policy.get("max_key_lifetime_days")
            effective_expiry = expiry
            if effective_expiry is None and max_days is not None:
                effective_expiry = _iso(_now() + timedelta(days=int(max_days)))
            if (
                effective_expiry is not None
                and max_days is not None
                and _parse_timestamp(effective_expiry) > _now() + timedelta(days=int(max_days))
            ):
                raise ControlPlaneValidationError(
                    "expires_at exceeds workspace max_key_lifetime_days"
                )
            key = {
                "id": _new_id("key"),
                "workspace_id": workspace_id,
                "name": name,
                "kind": kind,
                "owner_user_id": owner_user_id,
                "key_hash": self._secret_hash(secret),
                "fingerprint": self._secret_fingerprint(secret),
                "status": "active",
                "models": clean_models,
                "max_budget": limits["max_budget"],
                "budget_used": 0.0,
                "max_cost_usd": limits["max_cost_usd"],
                "rpm_limit": limits["rpm_limit"],
                "tpm_limit": limits["tpm_limit"],
                "expires_at": effective_expiry,
                "created_at": now,
                "updated_at": now,
                "rotated_at": None,
                "revoked_at": None,
                "created_by": actor.id,
                "previous_hashes": [],
                "auto_rotate": auto_rotate,
                "rotation_interval_days": rotation_interval_days,
                "next_rotation_at": next_rotation_at,
            }
            state["keys"][key["id"]] = key
            self._audit(
                state,
                actor,
                "key.create",
                "api_key",
                key["id"],
                details={
                    "workspace_id": workspace_id,
                    "name": name,
                    "kind": kind,
                    "owner_user_id": owner_user_id,
                    "expires_at": effective_expiry,
                    "auto_rotate": auto_rotate,
                    "rotation_interval_days": rotation_interval_days,
                },
            )
            result = _public_key(key, _now())
            result["secret"] = secret
            return result

        return self._atomic(_mutate)

    def list_keys(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        kind: str | None = None,
        owner_user_id: str | None = None,
        name: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in KEY_STATUSES:
            raise ControlPlaneValidationError(
                f"status filter must be one of {', '.join(KEY_STATUSES)}"
            )
        if kind is not None and kind not in KEY_KINDS:
            raise ControlPlaneValidationError(f"kind filter must be one of {', '.join(KEY_KINDS)}")
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            items = []
            for key in state["keys"].values():
                if (
                    allowed_workspace_ids is not None
                    and key.get("workspace_id") not in allowed_workspace_ids
                ):
                    continue
                if workspace_id is not None and key.get("workspace_id") != workspace_id:
                    continue
                if kind is not None and key.get("kind") != kind:
                    continue
                if owner_user_id is not None and key.get("owner_user_id") != owner_user_id:
                    continue
                if name is not None and name.lower() not in str(key.get("name") or "").lower():
                    continue
                computed = _key_effective_status(key, now)
                if status is not None and computed != status:
                    continue
                public = _public_key(key, now)
                public["status"] = computed
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"keys": page, "next_cursor": next_cursor}

    def get_key(self, key_id: str) -> dict[str, Any]:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            key = state["keys"].get(key_id)
        if key is None:
            raise ControlPlaneNotFoundError("key not found")
        return _public_key(key, now)

    def update_key(
        self,
        actor: AdminPrincipal,
        key_id: str,
        changes: dict[str, Any],
        *,
        acknowledge: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "name",
            "models",
            "expires_at",
            "lifetime_days",
            "max_budget",
            "max_cost_usd",
            "rpm_limit",
            "tpm_limit",
            "auto_rotate",
            "rotation_interval_days",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ControlPlaneValidationError(f"unknown key fields: {', '.join(sorted(unknown))}")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            key = state["keys"].get(key_id)
            if key is None:
                raise ControlPlaneNotFoundError("key not found")
            if _key_effective_status(key, _now()) == "revoked":
                raise ControlPlaneValidationError("revoked keys cannot be modified")
            workspace = self._require_workspace(state, str(key.get("workspace_id")))
            policy = workspace.get("policy") or {}
            proposed = dict(key)
            if "name" in changes:
                proposed["name"] = _string(changes["name"], "name")
            if "models" in changes:
                proposed["models"] = _allowlist(changes["models"], "models")
            if "expires_at" in changes:
                proposed["expires_at"] = _optional_timestamp(changes["expires_at"])
            if "lifetime_days" in changes:
                days = changes["lifetime_days"]
                if isinstance(days, bool) or not isinstance(days, int) or days < 1:
                    raise ControlPlaneValidationError("lifetime_days must be a positive integer")
                proposed["expires_at"] = _iso(_now() + timedelta(days=days))
            for field in ("max_budget", "max_cost_usd"):
                if field in changes:
                    proposed[field] = _optional_number(changes[field], field)
            for field in ("rpm_limit", "tpm_limit"):
                if field in changes:
                    proposed[field] = _optional_number(changes[field], field, integer=True)
            if "auto_rotate" in changes:
                if not isinstance(changes["auto_rotate"], bool):
                    raise ControlPlaneValidationError("auto_rotate must be a boolean")
                proposed["auto_rotate"] = changes["auto_rotate"]
            if "rotation_interval_days" in changes:
                interval = changes["rotation_interval_days"]
                if interval is not None and (
                    isinstance(interval, bool)
                    or not isinstance(interval, int)
                    or interval < 1
                    or interval > 3650
                ):
                    raise ControlPlaneValidationError(
                        "rotation_interval_days must be an integer between 1 and 3650"
                    )
                proposed["rotation_interval_days"] = interval
            if proposed.get("auto_rotate") and proposed.get("rotation_interval_days") is None:
                proposed["rotation_interval_days"] = 30
            max_days = policy.get("max_key_lifetime_days")
            expires_at = proposed.get("expires_at")
            if max_days is not None:
                if expires_at is None:
                    raise ControlPlaneValidationError(
                        "expires_at is required while workspace max_key_lifetime_days is set"
                    )
                if _parse_timestamp(expires_at) > _now() + timedelta(days=int(max_days)):
                    raise ControlPlaneValidationError(
                        "expires_at exceeds workspace max_key_lifetime_days"
                    )
            changes_list, limits_lowered, budgets_lowered = self._key_diff(key, proposed)
            keys_losing: list[dict[str, Any]] = []
            old_models = key.get("models")
            new_models = proposed.get("models")
            if _is_key_model_restriction(old_models, new_models):
                if old_models is None:
                    lost = ["*"]
                else:
                    lost = sorted(set(old_models) - set(new_models or []))
                keys_losing.append(
                    {"key_id": key_id, "name": proposed.get("name"), "lost_models": lost}
                )
            review, digest, reducing = self._review_response(
                operation="key.update",
                target={"type": "api_key", "id": key_id},
                changes=changes_list,
                keys_losing_models=keys_losing,
                limits_lowered=limits_lowered,
                budgets_lowered=budgets_lowered,
            )
            self._enforce_review(review, digest, reducing, acknowledge)
            now = self._now_iso()
            for field in allowed - {"lifetime_days"}:
                if field in changes:
                    key[field] = proposed[field] if field != "name" else proposed["name"]
            if "lifetime_days" in changes:
                key["expires_at"] = proposed["expires_at"]
            if "auto_rotate" in changes or "rotation_interval_days" in changes:
                if key.get("auto_rotate") and key.get("rotation_interval_days") is not None:
                    key["next_rotation_at"] = _iso(
                        _now() + timedelta(days=int(key["rotation_interval_days"]))
                    )
                else:
                    key["next_rotation_at"] = None
            key["updated_at"] = now
            self._audit(
                state,
                actor,
                "key.update",
                "api_key",
                key_id,
                details={"changes": changes_list},
                review_digest=digest if reducing else None,
            )
            result = _public_key(key, _now())
            if reducing:
                result["review_digest"] = digest
            return result

        return self._atomic(_mutate)

    def _key_diff(
        self, current: dict[str, Any], proposed: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        changes: list[dict[str, Any]] = []
        limits_lowered: list[dict[str, Any]] = []
        budgets_lowered: list[dict[str, Any]] = []
        for field in (
            "name",
            "models",
            "expires_at",
            "max_budget",
            "max_cost_usd",
            "rpm_limit",
            "tpm_limit",
            "auto_rotate",
            "rotation_interval_days",
        ):
            if current.get(field) != proposed.get(field):
                changes.append(
                    {
                        "scope": "key",
                        "key_id": current.get("id"),
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        for field in ("max_budget", "max_cost_usd"):
            if _is_lowering(current.get(field), proposed.get(field)):
                budgets_lowered.append(
                    {
                        "scope": "key",
                        "key_id": current.get("id"),
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        for field in ("rpm_limit", "tpm_limit"):
            if _is_lowering(current.get(field), proposed.get(field)):
                limits_lowered.append(
                    {
                        "scope": "key",
                        "key_id": current.get("id"),
                        "field": field,
                        "from": current.get(field),
                        "to": proposed.get(field),
                    }
                )
        if _is_allowed_time_shortened(current.get("expires_at"), proposed.get("expires_at")):
            limits_lowered.append(
                {
                    "scope": "key",
                    "key_id": current.get("id"),
                    "field": "expires_at",
                    "from": current.get("expires_at"),
                    "to": proposed.get("expires_at"),
                }
            )
        return changes, limits_lowered, budgets_lowered

    def _apply_key_rotation(
        self,
        key: dict[str, Any],
        secret: str,
        now_dt: datetime,
        grace_seconds: int,
    ) -> None:
        old_hash = key.get("key_hash")
        key["key_hash"] = self._secret_hash(secret)
        key["fingerprint"] = self._secret_fingerprint(secret)
        key["rotated_at"] = _iso(now_dt)
        key["updated_at"] = _iso(now_dt)
        if isinstance(old_hash, str) and old_hash:
            if grace_seconds > 0:
                _add_previous_hash(key, old_hash, now_dt, grace_seconds)
            else:
                key["previous_hashes"] = []
        elif grace_seconds <= 0:
            key["previous_hashes"] = []
        if key.get("auto_rotate") and key.get("rotation_interval_days") is not None:
            key["next_rotation_at"] = _iso(
                now_dt + timedelta(days=int(key["rotation_interval_days"]))
            )

    def rotate_key(
        self,
        actor: AdminPrincipal,
        key_id: str,
        *,
        expires_at: str | None = None,
        lifetime_days: int | None = None,
        grace_seconds: int | None = None,
        acknowledge: str | None = None,
    ) -> dict[str, Any]:
        effective_grace = _resolve_grace_seconds(grace_seconds, self.settings)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            key = state["keys"].get(key_id)
            if key is None:
                raise ControlPlaneNotFoundError("key not found")
            status = _key_effective_status(key, _now())
            if status == "revoked":
                raise ControlPlaneValidationError("revoked keys cannot be rotated")
            workspace = self._require_workspace(state, str(key.get("workspace_id")))
            policy = workspace.get("policy") or {}
            proposed_expiry = key.get("expires_at")
            if expires_at is not None or lifetime_days is not None:
                proposed_expiry = _resolve_expiry(
                    expires_at=expires_at,
                    lifetime_days=lifetime_days,
                    now=_now(),
                )
            if status == "expired" and (
                proposed_expiry is None or _parse_timestamp(proposed_expiry) <= _now()
            ):
                raise ControlPlaneValidationError(
                    "rotating an expired key requires a future expires_at or lifetime_days"
                )
            max_days = policy.get("max_key_lifetime_days")
            if (
                proposed_expiry is not None
                and max_days is not None
                and _parse_timestamp(proposed_expiry) > _now() + timedelta(days=int(max_days))
            ):
                raise ControlPlaneValidationError(
                    "expires_at exceeds workspace max_key_lifetime_days"
                )
            changes: list[dict[str, Any]] = []
            limits_lowered: list[dict[str, Any]] = []
            if proposed_expiry != key.get("expires_at"):
                changes.append(
                    {
                        "scope": "key",
                        "key_id": key_id,
                        "field": "expires_at",
                        "from": key.get("expires_at"),
                        "to": proposed_expiry,
                    }
                )
                if _is_allowed_time_shortened(key.get("expires_at"), proposed_expiry):
                    limits_lowered.append(
                        {
                            "scope": "key",
                            "key_id": key_id,
                            "field": "expires_at",
                            "from": key.get("expires_at"),
                            "to": proposed_expiry,
                        }
                    )
            review, digest, reducing = self._review_response(
                operation="key.rotate",
                target={"type": "api_key", "id": key_id},
                changes=changes,
                limits_lowered=limits_lowered,
            )
            # Rotation with a shorter lifetime is access-reducing; a plain
            # rotation changes the secret but does not remove access.
            self._enforce_review(review, digest, reducing, acknowledge)
            secret = generate_key()
            now_dt = _now()
            self._apply_key_rotation(key, secret, now_dt, effective_grace)
            key["expires_at"] = proposed_expiry
            if status == "expired":
                key["status"] = "active"
            self._audit(
                state,
                actor,
                "key.rotate",
                "api_key",
                key_id,
                details={
                    "expires_at": proposed_expiry,
                    "grace_seconds": effective_grace,
                    "grace_expires_at": _grace_expires_at(key, now_dt),
                    "revived": status == "expired",
                },
                review_digest=digest if reducing else None,
            )
            result = _public_key(key, now_dt)
            result["secret"] = secret
            if reducing:
                result["review_digest"] = digest
            return result

        return self._atomic(_mutate)

    def rotate_due_keys(
        self,
        actor: AdminPrincipal,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Rotate all active keys whose scheduled auto-rotation is due.

        Runs inside one store transaction, so concurrent replicas serialise
        and only one rotation per due key happens. New secrets are returned
        once in this response; callers must store them.
        """
        now_dt = now or _now()
        effective_grace = _resolve_grace_seconds(None, self.settings)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            rotated: list[dict[str, Any]] = []
            for key_id in sorted(state.get("keys", {})):
                key = state["keys"].get(key_id)
                if not isinstance(key, dict) or not key.get("auto_rotate"):
                    continue
                if _key_effective_status(key, now_dt) != "active":
                    continue
                interval = key.get("rotation_interval_days") or 30
                due_raw = key.get("next_rotation_at") or key.get("created_at")
                try:
                    due_at = _parse_timestamp(str(due_raw)) + (
                        timedelta(0)
                        if key.get("next_rotation_at")
                        else timedelta(days=int(interval))
                    )
                except ControlPlaneValidationError:
                    due_at = now_dt
                if due_at > now_dt:
                    continue
                secret = generate_key()
                old_hash = key.get("key_hash")
                self._apply_key_rotation(key, secret, now_dt, effective_grace)
                self._audit(
                    state,
                    actor,
                    "key.auto_rotate",
                    "api_key",
                    key_id,
                    details={
                        "grace_seconds": effective_grace,
                        "grace_expires_at": _grace_expires_at(key, now_dt),
                        "rotation_interval_days": interval,
                        "previous_hash_id": (
                            old_hash.split(":")[-1][:8] if isinstance(old_hash, str) else None
                        ),
                    },
                )
                result = _public_key(key, now_dt)
                result["secret"] = secret
                rotated.append(result)
            # Opportunistically drop expired grace hashes from all key types.
            self._prune_grace_hashes(state, now_dt)
            return {"rotated": rotated, "count": len(rotated)}

        return self._atomic(_mutate)

    def cleanup_expired_grace_hashes(
        self,
        actor: AdminPrincipal | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = now or _now()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            removed = self._prune_grace_hashes(state, now_dt)
            if actor is not None and removed:
                self._audit(
                    state,
                    actor,
                    "key.grace_cleanup",
                    "api_key",
                    "all",
                    details={"removed": removed},
                )
            return {"removed": removed}

        return self._atomic(_mutate)

    def _prune_grace_hashes(self, state: dict[str, Any], now_dt: datetime) -> int:
        removed = 0
        for collection in ("keys", "admin_keys", "scim_tokens"):
            for record in state.get(collection, {}).values():
                if not isinstance(record, dict) or "previous_hashes" not in record:
                    continue
                before = len(record.get("previous_hashes") or [])
                after = len(_prune_previous_hashes(record, now_dt))
                removed += max(0, before - after)
        return removed

    def key_transition(self, actor: AdminPrincipal, key_id: str, action: str) -> dict[str, Any]:
        if action not in {"enable", "disable", "revoke"}:
            raise ControlPlaneValidationError("unknown key action")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            key = state["keys"].get(key_id)
            if key is None:
                raise ControlPlaneNotFoundError("key not found")
            now_dt = _now()
            status = _key_effective_status(key, now_dt)
            now = _iso(now_dt)
            if action == "enable":
                if status == "revoked":
                    raise ControlPlaneValidationError("revoked keys cannot be enabled")
                if status == "expired":
                    raise ControlPlaneValidationError(
                        "expired keys cannot be enabled; extend expiry or rotate"
                    )
                if status != "disabled":
                    raise ControlPlaneValidationError("only disabled keys can be enabled")
                key["status"] = "active"
            elif action == "disable":
                if status == "revoked":
                    raise ControlPlaneValidationError("revoked keys cannot be disabled")
                if status != "active":
                    raise ControlPlaneValidationError("only active keys can be disabled")
                key["status"] = "disabled"
            else:
                if status == "revoked":
                    return _public_key(key, now_dt)
                key["status"] = "revoked"
                key["revoked_at"] = now
                key["previous_hashes"] = []
            key["updated_at"] = now
            self._audit(
                state,
                actor,
                f"key.{action}",
                "api_key",
                key_id,
                details={"from": status, "to": _key_effective_status(key, now_dt)},
            )
            return _public_key(key, now_dt)

        return self._atomic(_mutate)

    # ── Admin keys and sessions ──────────────────────────────────────────

    def create_admin_key(
        self,
        actor: AdminPrincipal,
        *,
        name: str,
        preset: str,
        scopes: list[str] | None = None,
        workspace_id: str | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)
        name = _string(name, "name")
        if preset not in ADMIN_KEY_PRESETS:
            raise ControlPlaneValidationError(
                f"preset must be one of {', '.join(sorted(ADMIN_KEY_PRESETS))}"
            )
        preset_scopes = ADMIN_KEY_PRESETS[preset]
        if workspace_id is not None:
            # Clamp workspace-scoped keys to workspace-relevant scopes even
            # when the caller picks a broader preset such as admin/operator.
            workspace_safe = frozenset(ADMIN_KEY_PRESETS["workspace-admin"]) | {
                "audit:read",
                "observability:read",
            }
            preset_scopes = preset_scopes & workspace_safe
        if scopes is None:
            effective_scopes = preset_scopes
        else:
            if not isinstance(scopes, list) or not all(isinstance(item, str) for item in scopes):
                raise ControlPlaneValidationError("scopes must be a list of strings")
            unknown = set(scopes) - set(SCOPES)
            if unknown:
                raise ControlPlaneValidationError(f"unknown scopes: {', '.join(sorted(unknown))}")
            if not set(scopes) <= preset_scopes:
                raise ControlPlaneValidationError(f"scopes must be a subset of the {preset} preset")
            effective_scopes = frozenset(scopes)
        expiry = _optional_timestamp(expires_at)
        secret = generate_key(prefix="sk-admin-og")
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            if workspace_id is not None:
                self._require_workspace(state, workspace_id)
            record = {
                "id": _new_id("adm"),
                "name": name,
                "preset": preset,
                "scopes": sorted(effective_scopes),
                "workspace_id": workspace_id,
                "key_hash": self._secret_hash(secret),
                "fingerprint": self._secret_fingerprint(secret),
                "status": "active",
                "expires_at": expiry,
                "created_at": now,
                "updated_at": now,
                "created_by": actor.id,
                "revoked_at": None,
                "previous_hashes": [],
            }
            state["admin_keys"][record["id"]] = record
            self._audit(
                state,
                actor,
                "admin_key.create",
                "admin_key",
                record["id"],
                details={
                    "name": name,
                    "preset": preset,
                    "scopes": sorted(effective_scopes),
                    "workspace_id": workspace_id,
                },
            )
            result = _public_admin_key(record, _now())
            result["secret"] = secret
            return result

        return self._atomic(_mutate)

    def list_admin_keys(
        self,
        *,
        preset: str | None = None,
        status: str | None = None,
        workspace_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in KEY_STATUSES:
            raise ControlPlaneValidationError("invalid admin key status filter")
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            items = []
            for record in state["admin_keys"].values():
                if (
                    allowed_workspace_ids is not None
                    and record.get("workspace_id") not in allowed_workspace_ids
                ):
                    continue
                if preset is not None and record.get("preset") != preset:
                    continue
                if workspace_id is not None and record.get("workspace_id") != workspace_id:
                    continue
                computed = _admin_key_effective_status(record, now)
                if status is not None and computed != status:
                    continue
                public = _public_admin_key(record, now)
                public["status"] = computed
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"admin_keys": page, "next_cursor": next_cursor}

    def get_admin_key_public(
        self,
        admin_key_id: str,
        *,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            record = state["admin_keys"].get(admin_key_id)
        if record is None:
            raise ControlPlaneNotFoundError("admin key not found")
        if (
            allowed_workspace_ids is not None
            and record.get("workspace_id") not in allowed_workspace_ids
        ):
            raise ControlPlaneNotFoundError("admin key not found")
        return _public_admin_key(record, _now())

    def _apply_secret_rotation(
        self,
        record: dict[str, Any],
        field: str,
        secret: str,
        now_dt: datetime,
        grace_seconds: int,
    ) -> None:
        old_hash = record.get(field)
        record[field] = self._secret_hash(secret)
        record["fingerprint"] = self._secret_fingerprint(secret)
        record["updated_at"] = _iso(now_dt)
        record["rotated_at"] = _iso(now_dt)
        if isinstance(old_hash, str) and old_hash:
            if grace_seconds > 0:
                _add_previous_hash(record, old_hash, now_dt, grace_seconds)
            else:
                record["previous_hashes"] = []
        elif grace_seconds <= 0:
            record["previous_hashes"] = []

    def rotate_admin_key(
        self,
        actor: AdminPrincipal,
        admin_key_id: str,
        *,
        grace_seconds: int | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)
        effective_grace = _resolve_grace_seconds(grace_seconds, self.settings)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = state["admin_keys"].get(admin_key_id)
            if record is None:
                raise ControlPlaneNotFoundError("admin key not found")
            if _admin_key_effective_status(record, _now()) == "revoked":
                raise ControlPlaneValidationError("revoked admin keys cannot be rotated")
            secret = generate_key(prefix="sk-admin-og")
            now_dt = _now()
            old_hash = record.get("key_hash")
            self._apply_secret_rotation(record, "key_hash", secret, now_dt, effective_grace)
            self._audit(
                state,
                actor,
                "admin_key.rotate",
                "admin_key",
                admin_key_id,
                details={
                    "grace_seconds": effective_grace,
                    "grace_expires_at": _grace_expires_at(record, now_dt),
                    "previous_hash_id": (
                        old_hash.split(":")[-1][:8] if isinstance(old_hash, str) else None
                    ),
                },
            )
            result = _public_admin_key(record, now_dt)
            result["secret"] = secret
            return result

        return self._atomic(_mutate)

    def revoke_admin_key(self, actor: AdminPrincipal, admin_key_id: str) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = state["admin_keys"].get(admin_key_id)
            if record is None:
                raise ControlPlaneNotFoundError("admin key not found")
            if record.get("status") != "revoked":
                record["status"] = "revoked"
                record["revoked_at"] = self._now_iso()
                record["updated_at"] = self._now_iso()
                record["previous_hashes"] = []
                self._audit(state, actor, "admin_key.revoke", "admin_key", admin_key_id)
            return _public_admin_key(record, _now())

        return self._atomic(_mutate)

    def authenticate_admin_token(self, token: str) -> AdminPrincipal | None:
        candidates = self._secret_candidates(token)
        return self._authenticate_admin_candidates(candidates, primary_hash=candidates[0])

    def authenticate_admin_key(self, key_hash: str) -> AdminPrincipal | None:
        return self._authenticate_admin_candidates([key_hash], primary_hash=None)

    def _authenticate_admin_candidates(
        self,
        candidates: list[str],
        *,
        primary_hash: str | None,
    ) -> AdminPrincipal | None:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            record, matched, matched_grace = _match_record_hash(
                state["admin_keys"].values(),
                "key_hash",
                candidates,
                now,
                include_grace=True,
            )
        if record is None:
            return None
        if (
            primary_hash is not None
            and not matched_grace
            and matched is not None
            and matched != primary_hash
        ):
            self._upgrade_stored_hash(
                "admin_keys",
                "key_hash",
                str(record.get("id")),
                str(record.get("key_hash") or ""),
                primary_hash,
            )
        status = _admin_key_effective_status(record, now)
        if status == "revoked":
            raise InvalidApiKeyError("invalid admin key")
        if status == "expired":
            raise KeyExpiredError("admin key has expired")
        if status == "disabled":
            raise KeyDisabledError("admin key is disabled")
        return AdminPrincipal(
            kind="admin_key",
            id=str(record["id"]),
            label=str(record.get("name") or record["id"]),
            scopes=frozenset(str(scope) for scope in record.get("scopes") or []),
            session=False,
            workspace_id=record.get("workspace_id"),
            preset=record.get("preset"),
        )

    def create_invite_session(
        self, *, user_id: str, invite_id: str, ttl_hours: int = 12
    ) -> dict[str, Any]:
        """Issue a dashboard session for a freshly accepted invite."""
        if ttl_hours < 1 or ttl_hours > 24 * 30:
            raise ControlPlaneValidationError("ttl_hours must be between 1 and 720")
        token = f"sess_{secrets.token_urlsafe(32)}"
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(hours=ttl_hours))

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = state["users"].get(user_id)
            if user is None or user.get("status") != "active":
                raise ControlPlaneNotFoundError("user not found")
            session = {
                "id": _new_id("ses"),
                "user_id": user_id,
                "token_hash": self._secret_hash(token),
                "created_at": now,
                "expires_at": expires,
                "revoked_at": None,
                "created_by": f"invite:{invite_id}",
            }
            state["sessions"][session["id"]] = session
            self._audit(
                state,
                None,
                "session.create",
                "session",
                session["id"],
                details={"user_id": user_id, "via": "invite", "invite_id": invite_id},
            )
            result = _public_session(session, _now())
            result["session_token"] = token
            result["user"] = dict(user)
            return result

        return self._atomic(_mutate)

    def create_session(
        self,
        actor: AdminPrincipal,
        *,
        user_id: str | None = None,
        email: str | None = None,
        name: str | None = None,
        role: str = "owner",
        ttl_hours: int = 12,
        _allow_sso_bypass: bool = False,
    ) -> dict[str, Any]:
        if not _allow_sso_bypass and self._sso_requires_sso():
            raise SsoRequiredError(
                "local session sign-in is disabled because SSO is required; "
                "use OIDC SSO or the audited break-glass recovery endpoint"
            )
        if actor.kind == "root":
            pass
        elif actor.session:
            self.require_dashboard_session(actor, require_org_admin=True)
        elif actor.kind == "admin_key":
            raise SessionRequiredError("admin keys cannot create dashboard sessions; sign in first")
        else:
            raise PermissionDeniedError("root key or dashboard session required")
        if role not in ORG_ROLES:
            raise ControlPlaneValidationError(f"role must be one of {', '.join(ORG_ROLES)}")
        if ttl_hours < 1 or ttl_hours > 24 * 30:
            raise ControlPlaneValidationError("ttl_hours must be between 1 and 720")
        email = _require_email(email) if email else None
        token = f"sess_{secrets.token_urlsafe(32)}"
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(hours=ttl_hours))

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = None
            if user_id is not None:
                user = state["users"].get(user_id)
                if user is None:
                    raise ControlPlaneNotFoundError("user not found")
            elif email is not None:
                for candidate in state["users"].values():
                    if candidate.get("email") == email:
                        user = candidate
                        break
            if user is None:
                bootstrap_email = email or "owner@localhost"
                user = {
                    "id": _new_id("usr"),
                    "email": bootstrap_email,
                    "name": (name or "Dashboard owner").strip(),
                    "status": "active",
                    "managed_by": "manual",
                    "created_at": now,
                    "updated_at": now,
                }
                state["users"][user["id"]] = user
            elif name is not None:
                user["name"] = name.strip()
                user["updated_at"] = now
            existing_roles = self.active_org_roles(state, user["id"], now=now_dt)
            if not existing_roles:
                role_record = _create_role_record(
                    state,
                    user["id"],
                    role=role,
                    scope="org",
                    workspace_id=None,
                    expires_at=None,
                    created_by=actor.id,
                    now=now,
                )
                self._audit(
                    state,
                    actor,
                    "role.assign",
                    "role_assignment",
                    role_record["id"],
                    details={"user_id": user["id"], "role": role, "scope": "org"},
                )
            session = {
                "id": _new_id("ses"),
                "user_id": user["id"],
                "token_hash": self._secret_hash(token),
                "created_at": now,
                "expires_at": expires,
                "revoked_at": None,
                "created_by": actor.id,
            }
            state["sessions"][session["id"]] = session
            self._audit(
                state,
                actor,
                "session.create",
                "session",
                session["id"],
                details={"user_id": user["id"]},
            )
            result = _public_session(session, _now())
            result["session_token"] = token
            result["user"] = dict(user)
            return result

        return self._atomic(_mutate)

    @staticmethod
    def _workspace_scoped_user_ids(
        state: dict[str, Any], allowed_workspace_ids: set[str]
    ) -> set[str]:
        visible: set[str] = set()
        for assignment in state.get("role_assignments", {}).values():
            if assignment.get("workspace_id") in allowed_workspace_ids:
                user_id = assignment.get("user_id")
                if user_id:
                    visible.add(str(user_id))
        for key in state.get("keys", {}).values():
            if key.get("workspace_id") in allowed_workspace_ids:
                owner = key.get("owner_user_id")
                if owner:
                    visible.add(str(owner))
        return visible

    def list_sessions(
        self,
        *,
        user_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            visible_users = (
                self._workspace_scoped_user_ids(state, allowed_workspace_ids)
                if allowed_workspace_ids is not None
                else None
            )
            items = []
            for session in state["sessions"].values():
                if user_id is not None and session.get("user_id") != user_id:
                    continue
                if visible_users is not None and session.get("user_id") not in visible_users:
                    continue
                public = _public_session(session, now)
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"sessions": page, "next_cursor": next_cursor}

    def revoke_session(self, actor: AdminPrincipal, session_id: str) -> dict[str, Any]:
        allowed = self.accessible_workspace_ids(actor)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            session = state["sessions"].get(session_id)
            if session is None:
                raise ControlPlaneNotFoundError("session not found")
            if allowed is not None:
                visible_users = self._workspace_scoped_user_ids(state, allowed)
                target_user = str(session.get("user_id") or "")
                own_user = (
                    actor.session
                    and actor.user_id is not None
                    and str(actor.user_id) == target_user
                )
                if target_user not in visible_users and not own_user:
                    raise PermissionDeniedError(
                        "session is outside this principal's workspace scope"
                    )
            if session.get("revoked_at") is None:
                session["revoked_at"] = self._now_iso()
                self._audit(state, actor, "session.revoke", "session", session_id)
            return _public_session(session, _now())

        return self._atomic(_mutate)

    def authenticate_session(self, token: str) -> AdminPrincipal | None:
        candidates = self._secret_candidates(token)
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            record, matched, _ = _match_record_hash(
                state["sessions"].values(), "token_hash", candidates, now
            )
        if record is None:
            return None
        if record.get("revoked_at") is not None:
            return None
        if _parse_timestamp(str(record.get("expires_at"))) <= now:
            return None
        user = state["users"].get(record.get("user_id"))
        if user is None or user.get("status") != "active":
            return None
        if matched is not None and matched != candidates[0]:
            self._upgrade_stored_hash(
                "sessions",
                "token_hash",
                str(record.get("id")),
                str(record.get("token_hash") or ""),
                candidates[0],
            )
        scopes, org_roles, _workspace_scopes = self.session_scopes(
            state, str(record.get("user_id")), now=now
        )
        return AdminPrincipal(
            kind="session",
            id=str(record["id"]),
            label=str(user.get("email") or record["id"]),
            scopes=scopes,
            session=True,
            user_id=str(record.get("user_id")),
            org_roles=org_roles,
        )

    # ── Device login (ADR-011 / issue #144) ─────────────────────────────

    def create_device_code(
        self,
        *,
        client_name: str = "og CLI",
        preset: str = "operator",
        ttl_seconds: int = DEVICE_CODE_TTL_SECONDS,
        interval_seconds: float = DEVICE_POLL_INTERVAL_SECONDS,
        source: str | None = None,
    ) -> dict[str, Any]:
        if preset not in ADMIN_KEY_PRESETS:
            raise ControlPlaneValidationError(
                f"preset must be one of {', '.join(sorted(ADMIN_KEY_PRESETS))}"
            )
        client_name = _string(client_name, "client_name")
        if ttl_seconds < 30 or ttl_seconds > 3600:
            raise ControlPlaneValidationError("ttl_seconds must be between 30 and 3600")
        interval_seconds = max(0.5, min(float(interval_seconds), 30.0))
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=ttl_seconds))
        device_code = secrets.token_urlsafe(32)
        user_code = "-".join(
            "".join(secrets.choice(_DEVICE_CODE_ALPHABET) for _ in range(4)) for _ in range(2)
        )
        source_key = str(source or "unknown")
        with _DEVICE_RATE_LOCK:
            cutoff = now_dt.timestamp() - _DEVICE_CREATE_WINDOW_SECONDS
            timestamps = [
                item for item in _DEVICE_CREATE_TIMES.get(source_key, []) if item >= cutoff
            ]
            if len(timestamps) >= _DEVICE_CREATE_MAX_PER_WINDOW:
                retry_after = max(
                    1.0, timestamps[0] + _DEVICE_CREATE_WINDOW_SECONDS - now_dt.timestamp()
                )
                raise RateLimitedError(
                    "device login request rate limit exceeded",
                    retry_after_s=retry_after,
                )
            timestamps.append(now_dt.timestamp())
            _DEVICE_CREATE_TIMES[source_key] = timestamps

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            codes = state["device_codes"]
            self._prune_device_codes(codes, now_dt)
            pending = sum(
                1
                for item in codes.values()
                if self._device_status(item, now_dt) in {"pending", "approved"}
            )
            if pending >= 500:
                raise RateLimitedError(
                    "too many pending device login requests",
                    retry_after_s=5.0,
                )
            record = {
                "id": _new_id("dev"),
                "device_code_hash": self._secret_hash(device_code),
                "user_code": user_code,
                "client_name": client_name,
                "preset": preset,
                "scopes": None,
                "workspace_id": None,
                "status": "pending",
                "created_at": now,
                "expires_at": expires,
                "interval_seconds": interval_seconds,
                "approved_at": None,
                "approved_by": None,
                "admin_key_id": None,
                "approved_expires_at": None,
                "token_secret_enc": None,
            }
            codes[record["id"]] = record
            self._audit(
                state,
                None,
                "device_code.create",
                "device_code",
                record["id"],
                details={"client_name": client_name, "preset": preset},
            )
            return {
                "device_code": device_code,
                "user_code": user_code,
                "expires_in": ttl_seconds,
                "interval": interval_seconds,
                "preset": preset,
            }

        return self._atomic(_mutate)

    def approve_device_code(
        self,
        actor: AdminPrincipal,
        *,
        user_code: str,
        preset: str | None = None,
        scopes: list[str] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        if actor.kind not in {"root", "legacy_admin"}:
            if not actor.session:
                raise SessionRequiredError(
                    "a dashboard owner/admin session or root key is required to approve device login"
                )
            self.require_dashboard_session(actor, require_org_admin=True)
        code = _string(user_code, "user_code").upper().replace(" ", "")
        if "-" not in code and len(code) == 8:
            code = f"{code[:4]}-{code[4:]}"
        now_dt = _now()
        now = _iso(now_dt)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = None
            for candidate in state["device_codes"].values():
                if candidate.get("user_code") == code:
                    record = candidate
                    break
            if record is None:
                raise ControlPlaneNotFoundError("unknown device code")
            status = self._device_status(record, now_dt)
            if status != "pending":
                raise ControlPlaneValidationError(f"device code is {status}")
            requested_preset = str(record.get("preset") or "operator")
            if preset is None and requested_preset == "admin":
                raise ControlPlaneValidationError(
                    "approving a requested admin preset requires an explicit preset selection"
                )
            chosen_preset = preset or requested_preset
            if chosen_preset not in ADMIN_KEY_PRESETS:
                raise ControlPlaneValidationError(
                    f"preset must be one of {', '.join(sorted(ADMIN_KEY_PRESETS))}"
                )
            preset_scopes = ADMIN_KEY_PRESETS[chosen_preset]
            if scopes is None:
                requested_scopes = record.get("scopes")
                if requested_scopes:
                    if not set(requested_scopes) <= preset_scopes:
                        requested_scopes = sorted(preset_scopes)
                    effective_scopes = frozenset(str(item) for item in requested_scopes)
                else:
                    effective_scopes = preset_scopes
            else:
                if not isinstance(scopes, list) or not all(
                    isinstance(item, str) for item in scopes
                ):
                    raise ControlPlaneValidationError("scopes must be a list of strings")
                unknown = set(scopes) - set(SCOPES)
                if unknown:
                    raise ControlPlaneValidationError(
                        f"unknown scopes: {', '.join(sorted(unknown))}"
                    )
                if not set(scopes) <= preset_scopes:
                    raise ControlPlaneValidationError(
                        f"scopes must be a subset of the {chosen_preset} preset"
                    )
                effective_scopes = frozenset(scopes)
            key_name = _string(
                name or str(record.get("client_name") or "og CLI"),
                "name",
            )
            secret = generate_key(prefix="sk-admin-og")
            key_record = {
                "id": _new_id("adm"),
                "name": key_name,
                "preset": chosen_preset,
                "scopes": sorted(effective_scopes),
                "workspace_id": record.get("workspace_id"),
                "key_hash": self._secret_hash(secret),
                "fingerprint": self._secret_fingerprint(secret),
                "status": "active",
                "expires_at": _iso(now_dt + timedelta(days=DEVICE_ADMIN_KEY_TTL_DAYS)),
                "created_at": now,
                "updated_at": now,
                "created_by": actor.id,
                "devices": True,
                "revoked_at": None,
                "previous_hashes": [],
            }
            state["admin_keys"][key_record["id"]] = key_record
            record["status"] = "approved"
            record["preset"] = chosen_preset
            record["scopes"] = sorted(effective_scopes)
            record["approved_at"] = now
            record["approved_expires_at"] = _iso(
                now_dt + timedelta(seconds=DEVICE_APPROVED_TTL_SECONDS)
            )
            record["approved_by"] = actor.to_actor()
            record["admin_key_id"] = key_record["id"]
            record.pop("token_secret", None)
            record["token_secret_enc"] = seal_text(secret, self.settings.root_key)
            self._audit(
                state,
                actor,
                "admin_key.create",
                "admin_key",
                key_record["id"],
                details={
                    "name": key_name,
                    "preset": chosen_preset,
                    "scopes": sorted(effective_scopes),
                    "device_login": True,
                },
            )
            self._audit(
                state,
                actor,
                "device_code.approve",
                "device_code",
                record["id"],
                details={"preset": chosen_preset, "admin_key_id": key_record["id"]},
            )
            return _public_device(record, now_dt)

        return self._atomic(_mutate)

    def poll_device_code(self, device_code: str) -> dict[str, Any]:
        device_code = _string(device_code, "device_code", max_length=512)
        candidates = self._secret_candidates(device_code)
        now_dt = _now()

        # Pending/denied/expired polls are read-only: they must not rewrite the
        # shared control-plane document. Only an approved code is consumed in
        # a transaction so exactly one poller receives the token.
        with _STATE_LOCK:
            state = self._load()
            existing = None
            for candidate in state.get("device_codes", {}).values():
                stored = candidate.get("device_code_hash")
                if isinstance(stored, str) and any(
                    constant_time_equals(stored, candidate_hash) for candidate_hash in candidates
                ):
                    existing = candidate
                    break
        if existing is None:
            raise ControlPlaneNotFoundError("unknown device code")
        existing_status = self._device_status(existing, now_dt)
        if existing_status == "pending":
            interval = float(existing.get("interval_seconds") or 2.0)
            poll_key = str(existing.get("id") or candidates[0])
            with _DEVICE_RATE_LOCK:
                last = _DEVICE_POLL_LAST.get(poll_key)
                if last is not None:
                    elapsed = now_dt.timestamp() - last
                    if elapsed < interval:
                        raise RateLimitedError(
                            "device authorization polling is too fast",
                            retry_after_s=max(0.5, interval - elapsed),
                        )
                _DEVICE_POLL_LAST[poll_key] = now_dt.timestamp()
            public = _public_device(existing, now_dt)
            public["interval"] = interval
            return public
        if existing_status != "approved" and not (
            existing_status == "expired" and str(existing.get("status") or "") == "approved"
        ):
            public = _public_device(existing, now_dt)
            public["status"] = existing_status
            return public

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record, matched, _ = _match_record_hash(
                state["device_codes"].values(),
                "device_code_hash",
                candidates,
                now_dt,
            )
            if record is None:
                raise ControlPlaneNotFoundError("unknown device code")
            if matched is not None and matched != candidates[0]:
                record["device_code_hash"] = candidates[0]
            status = self._device_status(record, now_dt)
            if status == "expired":
                record["status"] = "expired"
                record.pop("token_secret", None)
                record.pop("token_secret_enc", None)
                return _public_device(record, now_dt)
            if status == "approved":
                sealed = record.pop("token_secret_enc", None)
                legacy = record.pop("token_secret", None)
                try:
                    token = (
                        open_text(sealed, self.settings.root_key)
                        if sealed is not None
                        else (str(legacy) if legacy is not None else None)
                    )
                except Exception:
                    token = None
                record["status"] = "consumed"
                record["consumed_at"] = _iso(now_dt)
                admin_key = None
                if record.get("admin_key_id"):
                    stored = state["admin_keys"].get(str(record["admin_key_id"]))
                    if stored is not None:
                        admin_key = _public_admin_key(stored, now_dt)
                self._audit(
                    state,
                    None,
                    "device_code.token",
                    "device_code",
                    record["id"],
                    details={"admin_key_id": record.get("admin_key_id")},
                )
                result: dict[str, Any] = {
                    "status": "approved",
                    "token": token,
                    "admin_key": admin_key,
                    "preset": record.get("preset"),
                }
                if token is None:
                    result["status"] = "consumed"
                    result.pop("token", None)
                return result
            return _public_device(record, now_dt)

        return self._atomic(_mutate)

    def deny_device_code(self, actor: AdminPrincipal, *, user_code: str) -> dict[str, Any]:
        if actor.kind not in {"root", "legacy_admin"}:
            if not actor.session:
                raise SessionRequiredError(
                    "a dashboard owner/admin session or root key is required to deny device login"
                )
            self.require_dashboard_session(actor, require_org_admin=True)
        code = _string(user_code, "user_code").upper().replace(" ", "")
        if "-" not in code and len(code) == 8:
            code = f"{code[:4]}-{code[4:]}"
        now_dt = _now()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            for candidate in state["device_codes"].values():
                if candidate.get("user_code") == code:
                    if self._device_status(candidate, now_dt) == "pending":
                        candidate["status"] = "denied"
                        self._audit(
                            state,
                            actor,
                            "device_code.deny",
                            "device_code",
                            candidate["id"],
                        )
                    return _public_device(candidate, now_dt)
            raise ControlPlaneNotFoundError("unknown device code")

        return self._atomic(_mutate)

    def get_device_request(self, user_code: str) -> dict[str, Any] | None:
        """Public details for the browser approval page (no secret material)."""
        if not user_code:
            return None
        code = _string(user_code, "user_code").upper().replace(" ", "")
        if "-" not in code and len(code) == 8:
            code = f"{code[:4]}-{code[4:]}"
        now_dt = _now()
        with _STATE_LOCK:
            state = self._load()
            for candidate in state.get("device_codes", {}).values():
                if candidate.get("user_code") == code:
                    return {
                        "user_code": code,
                        "client_name": candidate.get("client_name"),
                        "preset": candidate.get("preset"),
                        "status": self._device_status(candidate, now_dt),
                        "expires_at": candidate.get("expires_at"),
                    }
        return None

    @staticmethod
    def _device_status(record: dict[str, Any], now: datetime) -> str:
        status = str(record.get("status") or "pending")
        try:
            if status == "pending":
                if _parse_timestamp(str(record["expires_at"])) <= now:
                    return "expired"
            elif status == "approved":
                approved_expires = record.get("approved_expires_at")
                if approved_expires and _parse_timestamp(str(approved_expires)) <= now:
                    return "expired"
                if not approved_expires and _parse_timestamp(str(record["expires_at"])) <= now:
                    return "expired"
        except ControlPlaneValidationError:
            return "expired"
        return status

    @staticmethod
    def _prune_device_codes(codes: dict[str, Any], now: datetime) -> None:
        stale_before = now - timedelta(hours=1)
        for key, record in list(codes.items()):
            status = str(record.get("status") or "pending")
            try:
                expires = _parse_timestamp(str(record.get("expires_at")))
            except ControlPlaneValidationError:
                expires = stale_before
            if status in {"expired", "denied", "consumed"}:
                codes.pop(key, None)
                continue
            if status == "approved":
                approved = record.get("approved_expires_at")
                try:
                    approved_expires = _parse_timestamp(str(approved)) if approved else expires
                except ControlPlaneValidationError:
                    approved_expires = stale_before
                if approved_expires <= now:
                    codes.pop(key, None)
                continue
            if expires <= stale_before:
                codes.pop(key, None)

    def authz_matrix(self) -> dict[str, Any]:
        return {
            "scopes": list(SCOPES),
            "admin_key_presets": {
                name: sorted(scopes) for name, scopes in sorted(ADMIN_KEY_PRESETS.items())
            },
            "org_roles": list(ORG_ROLES),
            "workspace_roles": list(WORKSPACE_ROLES),
            "sensitive_operations": [
                "granting org owner/admin role",
                "granting workspace_admin role",
                "creating/rotating/revoking admin keys",
                "applying policy files",
                "changing SSO sign-in settings",
                "creating/rotating/revoking SCIM tokens",
                "releasing a SCIM disable hold",
            ],
        }

    # ── OIDC SSO ─────────────────────────────────────────────────────────

    def _sso_effective_settings(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        if state is None:
            with _STATE_LOCK:
                state = self._load()
        stored = state.get("sso") or {}
        settings = self.settings

        def pick(key: str, fallback: Any) -> Any:
            value = stored.get(key)
            return fallback if value is None else value

        raw_map = pick("group_role_map", settings.sso_group_role_map)
        try:
            group_role_map = oidc.normalize_group_role_map(raw_map)
        except ValueError as exc:
            raise ControlPlaneValidationError(str(exc)) from exc
        raw_domains = pick("allowed_email_domains", settings.sso_allowed_email_domains)
        if not isinstance(raw_domains, list):
            raise ControlPlaneValidationError("allowed_email_domains must be a list of domains")
        domains: list[str] = []
        for item in raw_domains:
            if not isinstance(item, str) or not item.strip():
                raise ControlPlaneValidationError(
                    "allowed_email_domains entries must be non-empty strings"
                )
            domain = item.strip().lower().lstrip("@")
            if "@" in domain or "/" in domain or " " in domain:
                raise ControlPlaneValidationError("allowed_email_domains entries must be domains")
            if domain not in domains:
                domains.append(domain)
        default_role = pick("default_org_role", settings.sso_default_org_role)
        if default_role == "":
            default_role = None
        if default_role is not None and default_role not in ORG_ROLES:
            raise ControlPlaneValidationError("default_org_role must be a valid org role")
        groups_claim = pick("groups_claim", settings.sso_groups_claim)
        if not isinstance(groups_claim, str) or not groups_claim.strip():
            raise ControlPlaneValidationError("groups_claim must be a non-empty string")
        return {
            "require_sso": bool(pick("require_sso", settings.sso_require_sso)),
            "group_role_map": group_role_map,
            "allowed_email_domains": domains,
            "default_org_role": default_role,
            "groups_claim": groups_claim.strip(),
        }

    def _sso_requires_sso(self) -> bool:
        try:
            return bool(self._sso_effective_settings()["require_sso"])
        except Exception:
            # Fail closed: malformed stored SSO settings must not silently
            # disable require-SSO.
            return True

    def _sso_provider_config(
        self,
        *,
        redirect_uri: str,
        settings: dict[str, Any] | None = None,
    ) -> oidc.OIDCProviderConfig:
        effective = settings or self._sso_effective_settings()
        scopes = tuple(
            part for part in self.settings.sso_scopes.replace(",", " ").split() if part
        ) or ("openid", "profile", "email")
        return oidc.OIDCProviderConfig(
            provider_id="default",
            preset=self.settings.sso_preset,
            display_name=self.settings.sso_display_name,
            issuer=self.settings.sso_issuer or "",
            client_id=self.settings.sso_client_id or "",
            client_secret=self.settings.sso_client_secret,
            redirect_uri=redirect_uri,
            scopes=scopes,
            groups_claim=str(effective["groups_claim"]),
            authorization_endpoint=self.settings.sso_authorization_endpoint,
            token_endpoint=self.settings.sso_token_endpoint,
            jwks_uri=self.settings.sso_jwks_uri,
            userinfo_endpoint=self.settings.sso_userinfo_endpoint,
            timeout=self.settings.sso_http_timeout,
        )

    def _sso_settings_public(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        effective = self._sso_effective_settings(state)
        provider = self._sso_provider_config(
            redirect_uri=self.settings.sso_redirect_uri or "", settings=effective
        )
        return {
            "enabled": bool(self.settings.sso_enabled and oidc.configured(provider)),
            "configured": oidc.configured(provider),
            "preset": provider.preset,
            "presets": oidc.PROVIDER_PRESETS,
            "display_name": provider.display_name,
            "issuer": provider.issuer or None,
            "client_id": provider.client_id or None,
            "client_secret_configured": bool(provider.client_secret),
            "redirect_uri": provider.redirect_uri or None,
            "post_login_redirect": self.settings.sso_post_login_redirect,
            "scopes": list(provider.scopes),
            "account_linking": self.settings.sso_account_linking,
            "auto_provision": self.settings.sso_auto_provision,
            "session_ttl_hours": self.settings.sso_session_ttl_hours,
            "recovery_endpoint": "/admin/v1/sso/recovery",
            **effective,
        }

    def sso_public_config(self) -> dict[str, Any]:
        """Sign-in metadata safe for unauthenticated browsers."""
        full = self._sso_settings_public()
        public_keys = (
            "enabled",
            "configured",
            "preset",
            "presets",
            "display_name",
            "issuer",
            "client_id",
            "client_secret_configured",
            "redirect_uri",
            "post_login_redirect",
            "scopes",
            "recovery_endpoint",
            "require_sso",
            "session_ttl_hours",
        )
        return {key: full[key] for key in public_keys if key in full}

    def sso_settings(self) -> dict[str, Any]:
        return self._sso_settings_public()

    def _configured_sso_redirect_uri(self) -> str | None:
        configured = self.settings.sso_redirect_uri
        if configured:
            return configured
        public_url = self.settings.public_url
        if public_url:
            return public_url.rstrip("/") + "/admin/v1/sso/callback"
        return None

    def _validated_post_login_redirect(self) -> str | None:
        redirect = self.settings.sso_post_login_redirect
        if not redirect:
            return None
        from urllib.parse import urlsplit

        parsed = urlsplit(redirect)
        if not parsed.scheme and not parsed.netloc:
            if not redirect.startswith("/") or redirect.startswith("//") or "\\" in redirect:
                raise ControlPlaneValidationError(
                    "SSO_POST_LOGIN_REDIRECT must be a same-origin path or URL"
                )
            return redirect
        allowed_origins: set[tuple[str, str]] = set()
        for candidate in (self._configured_sso_redirect_uri(), self.settings.public_url or ""):
            if candidate:
                parts = urlsplit(candidate)
                if parts.scheme and parts.netloc:
                    allowed_origins.add((parts.scheme.lower(), parts.netloc.lower()))
        if not allowed_origins:
            raise ControlPlaneValidationError(
                "SSO_POST_LOGIN_REDIRECT requires a configured same-origin SSO_REDIRECT_URI "
                "or PUBLIC_URL"
            )
        if (
            parsed.username
            or parsed.password
            or (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
            )
            not in allowed_origins
        ):
            raise ControlPlaneValidationError(
                "SSO_POST_LOGIN_REDIRECT must be same-origin with the gateway"
            )
        return redirect

    def begin_sso_login(self, *, redirect_uri: str | None = None) -> dict[str, Any]:
        if not self.settings.sso_enabled:
            raise ControlPlaneValidationError("SSO is disabled")
        with _STATE_LOCK:
            state = self._load()
        effective = self._sso_effective_settings(state)
        configured_redirect = self._configured_sso_redirect_uri()
        if configured_redirect is None:
            raise ControlPlaneValidationError("SSO_REDIRECT_URI (or PUBLIC_URL) must be configured")
        if redirect_uri is not None and redirect_uri != configured_redirect:
            raise ControlPlaneValidationError(
                "redirect_uri does not match the configured SSO redirect URI"
            )
        target_redirect = configured_redirect
        config = self._sso_provider_config(redirect_uri=target_redirect, settings=effective)
        if not oidc.configured(config):
            raise ControlPlaneValidationError("SSO is not configured")
        try:
            discovery = oidc.discover(config)
        except oidc.OIDCError as exc:
            raise ControlPlaneValidationError(str(exc)) from exc
        state_token = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=self.settings.sso_state_ttl_seconds))
        request_id = _new_id("ssoauth")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            requests_map = state.setdefault("sso_auth_requests", {})
            for key, item in list(requests_map.items()):
                try:
                    stale = _parse_timestamp(str(item.get("expires_at"))) < now_dt - timedelta(
                        hours=1
                    )
                except Exception:
                    stale = True
                if stale:
                    requests_map.pop(key, None)
            requests_map[request_id] = {
                "id": request_id,
                "state_hash": self._secret_hash(state_token),
                "nonce": nonce,
                "code_verifier": verifier,
                "redirect_uri": target_redirect,
                "issuer": oidc.normalize_issuer(config.issuer),
                "created_at": now,
                "expires_at": expires,
                "used_at": None,
            }
            self._audit(
                state,
                None,
                "sso.login.begin",
                "sso_auth_request",
                request_id,
                details={"issuer": oidc.normalize_issuer(config.issuer)},
            )
            return {"id": request_id}

        self._atomic(_mutate)
        url = oidc.build_authorization_url(
            discovery=discovery,
            config=config,
            state=state_token,
            nonce=nonce,
            code_challenge=challenge,
        )
        return {
            "authorization_url": url,
            "state": state_token,
            "expires_at": expires,
        }

    def complete_sso_login(self, *, code: str, state: str) -> dict[str, Any]:
        code = _string(code, "code")
        state = _string(state, "state")
        candidates = self._secret_candidates(state)
        now_dt = _now()
        post_login_redirect = self._validated_post_login_redirect()

        def _consume(state_doc: dict[str, Any]) -> dict[str, Any]:
            record, matched, _ = _match_record_hash(
                state_doc.get("sso_auth_requests", {}).values(),
                "state_hash",
                candidates,
                now_dt,
            )
            if record is None or record.get("used_at") is not None:
                raise ControlPlaneValidationError("invalid or already used SSO state")
            if matched is not None and matched != candidates[0]:
                record["state_hash"] = candidates[0]
            if _parse_timestamp(str(record.get("expires_at"))) <= now_dt:
                raise ControlPlaneValidationError("SSO authorization request has expired")
            record["used_at"] = self._now_iso()
            return dict(record)

        auth_request = self._atomic(_consume)
        if not self.settings.sso_enabled:
            raise ControlPlaneValidationError("SSO is disabled")
        with _STATE_LOCK:
            state_doc = self._load()
        effective = self._sso_effective_settings(state_doc)
        config = self._sso_provider_config(
            redirect_uri=str(auth_request["redirect_uri"]), settings=effective
        )
        if not oidc.configured(config):
            raise ControlPlaneValidationError("SSO is not configured")
        try:
            discovery = oidc.discover(config)
            token_payload = oidc.exchange_code(
                discovery=discovery,
                config=config,
                code=code,
                code_verifier=str(auth_request["code_verifier"]),
            )
            jwks = oidc.fetch_jwks(discovery=discovery, config=config)
            claims = oidc.verify_id_token(
                token=token_payload["id_token"],
                jwks=jwks,
                issuer=config.issuer,
                client_id=config.client_id,
                nonce=str(auth_request["nonce"]),
            )
            access_token = token_payload.get("access_token")
            if isinstance(access_token, str) and access_token:
                userinfo = oidc.fetch_userinfo(
                    discovery=discovery, config=config, access_token=access_token
                )
                if userinfo:
                    claims = {**userinfo, **claims}
        except oidc.OIDCError as exc:
            raise ControlPlaneValidationError(str(exc)) from exc

        email_claim = claims.get("email") or claims.get("preferred_username")
        if not isinstance(email_claim, str) or not email_claim.strip():
            raise ControlPlaneValidationError("OIDC provider did not return an email address")
        try:
            email = _require_email(email_claim)
        except ControlPlaneValidationError as exc:
            raise ControlPlaneValidationError("OIDC provider returned an invalid email") from exc
        email_verified_raw = claims.get("email_verified")
        email_verified = email_verified_raw is True or str(email_verified_raw).lower() == "true"
        if str(email_verified_raw).lower() == "false":
            raise ControlPlaneValidationError("OIDC email address is not verified")
        domains = effective["allowed_email_domains"]
        if domains:
            domain = email.rsplit("@", 1)[-1]
            if domain not in domains:
                raise PermissionDeniedError("email domain is not allowed by SSO policy")
        raw_groups = claims.get(effective["groups_claim"])
        if isinstance(raw_groups, str):
            groups = [raw_groups]
        elif isinstance(raw_groups, list):
            groups = [str(item) for item in raw_groups if isinstance(item, (str, int))]
        else:
            groups = []
        grouped: list[str] = []
        for group in groups:
            if group not in grouped:
                grouped.append(group)
        subject = str(claims["sub"])
        issuer = oidc.normalize_issuer(config.issuer)
        display_name = claims.get("name")
        if not isinstance(display_name, str) or not display_name.strip():
            given = str(claims.get("given_name") or "").strip()
            family = str(claims.get("family_name") or "").strip()
            display_name = " ".join(part for part in (given, family) if part) or email.split("@")[0]
        display_name = display_name.strip()
        group_map = effective["group_role_map"]
        desired_roles: list[tuple[str, str, str | None]] = []
        for group in grouped:
            mapping = group_map.get(group)
            if not mapping:
                continue
            if mapping.get("org_role"):
                desired_roles.append(("org", mapping["org_role"], None))
            if mapping.get("workspace_role") and mapping.get("workspace_id"):
                desired_roles.append(
                    ("workspace", mapping["workspace_role"], mapping["workspace_id"])
                )
        if not any(scope == "org" for scope, _role, _ws in desired_roles):
            default_role = effective["default_org_role"]
            if default_role:
                desired_roles.append(("org", default_role, None))

        session_token = f"sess_{secrets.token_urlsafe(32)}"
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(hours=self.settings.sso_session_ttl_hours))

        def _mutate(state_doc: dict[str, Any]) -> dict[str, Any]:
            identity = None
            for candidate in state_doc.get("sso_identities", {}).values():
                if (
                    oidc.normalize_issuer(str(candidate.get("issuer") or "")) == issuer
                    and candidate.get("subject") == subject
                ):
                    identity = candidate
                    break
            user = None
            if identity is not None:
                user = state_doc["users"].get(identity.get("user_id"))
                if user is None:
                    raise PermissionDeniedError("linked SSO user no longer exists")
                if user.get("status") != "active":
                    raise PermissionDeniedError("user is disabled")
            else:
                for candidate in state_doc["users"].values():
                    if candidate.get("email") == email:
                        user = candidate
                        break
                if user is not None:
                    if user.get("status") != "active":
                        raise PermissionDeniedError("user is disabled")
                    if self.settings.sso_account_linking != "verified_email" or not email_verified:
                        raise EmailTakenError(
                            "email is already linked to another user; enable verified email "
                            "account linking or link the identity explicitly"
                        )
                else:
                    if not self.settings.sso_auto_provision:
                        raise PermissionDeniedError("user is not provisioned")
                    user = {
                        "id": _new_id("usr"),
                        "email": email,
                        "name": display_name,
                        "status": "active",
                        "managed_by": "oidc",
                        "created_at": now,
                        "updated_at": now,
                    }
                    state_doc["users"][user["id"]] = user
                identity = {
                    "id": _new_id("ssoid"),
                    "provider_id": config.provider_id,
                    "issuer": issuer,
                    "subject": subject,
                    "user_id": user["id"],
                    "email": email,
                    "linked_at": now,
                    "linked_via": "verified_email" if user.get("managed_by") != "oidc" else "auto",
                    "last_login_at": now,
                }
                state_doc.setdefault("sso_identities", {})[identity["id"]] = identity
                self._audit(
                    state_doc,
                    None,
                    "sso.identity.link",
                    "user",
                    user["id"],
                    details={
                        "identity_id": identity["id"],
                        "issuer": issuer,
                        "email": email,
                    },
                )
            if user.get("managed_by") != "scim":
                if display_name and display_name != user.get("name"):
                    user["name"] = display_name
                if email != user.get("email"):
                    taken = any(
                        other.get("id") != user.get("id") and other.get("email") == email
                        for other in state_doc["users"].values()
                    )
                    if not taken:
                        user["email"] = email
            user["oidc_groups"] = grouped
            _refresh_user_groups(state_doc, user)
            user["updated_at"] = now
            identity["email"] = email
            identity["last_login_at"] = now
            actor = AdminPrincipal(
                kind="sso",
                id=str(identity["id"]),
                label=email,
                scopes=frozenset(),
                session=False,
                user_id=str(user["id"]),
            )
            _sync_source_roles(
                state_doc,
                str(user["id"]),
                desired_roles,
                source_prefix="sso:",
                created_by=f"sso:{config.provider_id}",
                actor=actor,
                now=now,
                audit=self._audit,
            )
            session = {
                "id": _new_id("ses"),
                "user_id": user["id"],
                "token_hash": self._secret_hash(session_token),
                "created_at": now,
                "expires_at": expires,
                "revoked_at": None,
                "created_by": f"sso:{identity['id']}",
                "auth_method": "oidc",
                "identity_id": identity["id"],
            }
            state_doc["sessions"][session["id"]] = session
            self._audit(
                state_doc,
                actor,
                "sso.login",
                "user",
                user["id"],
                details={
                    "identity_id": identity["id"],
                    "issuer": issuer,
                    "groups": grouped,
                    "session_id": session["id"],
                },
            )
            scopes, org_roles, workspace_scopes = self.session_scopes(
                state_doc, str(user["id"]), now=now_dt
            )
            workspace_roles: dict[str, list[str]] = {}
            for assignment in state_doc["role_assignments"].values():
                if assignment.get("user_id") != user["id"]:
                    continue
                if assignment.get("scope") != "workspace":
                    continue
                if not _assignment_active(assignment, now_dt):
                    continue
                ws_id = str(assignment.get("workspace_id"))
                workspace_roles.setdefault(ws_id, [])
                role_name = str(assignment.get("role"))
                if role_name not in workspace_roles[ws_id]:
                    workspace_roles[ws_id].append(role_name)
            for values in workspace_roles.values():
                values.sort()
            return {
                "session_token": session_token,
                "session": _public_session(session, now_dt),
                "user": dict(user),
                "scopes": sorted(scopes),
                "org_roles": sorted(org_roles),
                "workspace_roles": workspace_roles,
                "workspace_scopes": {key: sorted(value) for key, value in workspace_scopes.items()},
                "identity": dict(identity),
                "redirect": post_login_redirect,
            }

        return self._atomic(_mutate)

    def update_sso_settings(
        self,
        actor: AdminPrincipal,
        changes: dict[str, Any],
        *,
        acknowledge: str | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)
        allowed = {
            "require_sso",
            "group_role_map",
            "allowed_email_domains",
            "default_org_role",
            "groups_claim",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ControlPlaneValidationError(f"unknown SSO settings: {', '.join(sorted(unknown))}")
        if not changes:
            raise ControlPlaneValidationError("no SSO settings changes supplied")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            current = self._sso_effective_settings(state)
            normalized: dict[str, Any] = {}
            if "require_sso" in changes:
                if not isinstance(changes["require_sso"], bool):
                    raise ControlPlaneValidationError("require_sso must be a boolean")
                normalized["require_sso"] = changes["require_sso"]
            if "group_role_map" in changes:
                try:
                    mapping = oidc.normalize_group_role_map(changes["group_role_map"])
                except ValueError as exc:
                    raise ControlPlaneValidationError(str(exc)) from exc
                for entry in mapping.values():
                    ws_id = entry.get("workspace_id")
                    if ws_id and ws_id not in state.get("workspaces", {}):
                        raise ControlPlaneValidationError(
                            f"group role map references unknown workspace: {ws_id}"
                        )
                normalized["group_role_map"] = mapping
            if "allowed_email_domains" in changes:
                raw_domains = changes["allowed_email_domains"]
                if raw_domains is None:
                    raw_domains = []
                if not isinstance(raw_domains, list):
                    raise ControlPlaneValidationError(
                        "allowed_email_domains must be a list of domains"
                    )
                domains: list[str] = []
                for item in raw_domains:
                    if not isinstance(item, str) or not item.strip():
                        raise ControlPlaneValidationError(
                            "allowed_email_domains entries must be non-empty strings"
                        )
                    domain = item.strip().lower().lstrip("@")
                    if "@" in domain or "/" in domain or " " in domain:
                        raise ControlPlaneValidationError(
                            "allowed_email_domains entries must be domains"
                        )
                    if domain not in domains:
                        domains.append(domain)
                normalized["allowed_email_domains"] = domains
            if "default_org_role" in changes:
                role = changes["default_org_role"]
                if role is not None:
                    if not isinstance(role, str) or role.strip() not in ORG_ROLES:
                        raise ControlPlaneValidationError(
                            f"default_org_role must be one of {', '.join(ORG_ROLES)} or null"
                        )
                    role = role.strip()
                normalized["default_org_role"] = role
            if "groups_claim" in changes:
                claim = changes["groups_claim"]
                if not isinstance(claim, str) or not claim.strip():
                    raise ControlPlaneValidationError("groups_claim must be a non-empty string")
                normalized["groups_claim"] = claim.strip()
            diff: list[dict[str, Any]] = []
            for field, new_value in normalized.items():
                old_value = current.get(field)
                if old_value != new_value:
                    diff.append(
                        {"scope": "sso", "field": field, "from": old_value, "to": new_value}
                    )
            if not diff:
                return {"settings": self._sso_settings_public(state), "changes": []}
            review = {
                "operation": "sso.settings.update",
                "target": {"type": "sso", "id": "default"},
                "changes": diff,
            }
            digest = _digest(review)
            if acknowledge is None or acknowledge != digest:
                raise ReviewRequiredError(
                    "SSO settings changes require confirmation with the review digest",
                    review=review,
                    digest=digest,
                )
            stored = state.setdefault("sso", {})
            for field, value in normalized.items():
                stored[field] = value
            stored["updated_at"] = self._now_iso()
            self._audit(
                state,
                actor,
                "sso.settings.update",
                "sso",
                "default",
                details={"changes": diff},
                review_digest=digest,
            )
            return {"settings": self._sso_settings_public(state), "changes": diff}

        return self._atomic(_mutate)

    def list_sso_identities(self) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            identities = [dict(item) for item in state.get("sso_identities", {}).values()]
        identities.sort(key=lambda item: (str(item.get("linked_at")), str(item.get("id"))))
        return {"identities": identities}

    def unlink_sso_identity(self, actor: AdminPrincipal, identity_id: str) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            identity = state.get("sso_identities", {}).get(identity_id)
            if identity is None:
                raise ControlPlaneNotFoundError("SSO identity not found")
            state["sso_identities"].pop(identity_id, None)
            self._audit(
                state,
                actor,
                "sso.identity.unlink",
                "sso_identity",
                identity_id,
                details={"user_id": identity.get("user_id"), "issuer": identity.get("issuer")},
            )
            return dict(identity)

        return self._atomic(_mutate)

    def create_recovery_session(
        self, actor: AdminPrincipal, *, reason: str, confirm: str
    ) -> dict[str, Any]:
        if actor.kind != "root":
            raise PermissionDeniedError("root key is required for break-glass recovery")
        if confirm != "break-glass":
            raise ControlPlaneValidationError("confirm must be 'break-glass' for recovery")
        reason = _string(reason, "reason", max_length=500)
        result = self.create_session(
            actor,
            role="owner",
            ttl_hours=1,
            _allow_sso_bypass=True,
        )

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            session_id = result.get("session", {}).get("id")
            self._audit(
                state,
                actor,
                "sso.recovery",
                "session",
                session_id,
                details={"reason": reason, "auth_method": "recovery"},
            )
            return result

        self._atomic(_mutate)
        result["recovery"] = True
        return result

    # ── SCIM 2.0 provisioning ────────────────────────────────────────────

    def create_scim_token(
        self,
        actor: AdminPrincipal,
        *,
        name: str = "scim",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)
        name = _string(name or "scim", "name")
        expiry = _optional_timestamp(expires_at)
        prefix = self.settings.scim_token_prefix or "scim_"
        secret = f"{prefix}{secrets.token_urlsafe(32)}"
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record: dict[str, Any] = {
                "id": _new_id("scimtok"),
                "name": name,
                "token_hash": self._secret_hash(secret),
                "fingerprint": self._secret_fingerprint(secret),
                "status": "active",
                "expires_at": expiry,
                "created_at": now,
                "updated_at": now,
                "rotated_at": None,
                "revoked_at": None,
                "created_by": actor.id,
                "previous_hashes": [],
            }
            state.setdefault("scim_tokens", {})[record["id"]] = record
            self._audit(
                state,
                actor,
                "scim_token.create",
                "scim_token",
                record["id"],
                details={"name": name, "expires_at": expiry},
            )
            result = _public_scim_token(record, _now())
            result["token"] = secret
            return result

        return self._atomic(_mutate)

    def list_scim_tokens(
        self,
        *,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if status is not None and status not in {"active", "revoked", "expired"}:
            raise ControlPlaneValidationError("invalid SCIM token status filter")
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            items = []
            for record in state.get("scim_tokens", {}).values():
                computed = _scim_token_effective_status(record, now)
                if status is not None and computed != status:
                    continue
                public = _public_scim_token(record, now)
                public["status"] = computed
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"scim_tokens": page, "next_cursor": next_cursor}

    def rotate_scim_token(
        self,
        actor: AdminPrincipal,
        token_id: str,
        *,
        grace_seconds: int | None = None,
    ) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)
        effective_grace = _resolve_grace_seconds(grace_seconds, self.settings)
        prefix = self.settings.scim_token_prefix or "scim_"
        secret = f"{prefix}{secrets.token_urlsafe(32)}"

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = state.get("scim_tokens", {}).get(token_id)
            if record is None:
                raise ControlPlaneNotFoundError("SCIM token not found")
            if _scim_token_effective_status(record, _now()) == "revoked":
                raise ControlPlaneValidationError("revoked SCIM tokens cannot be rotated")
            now_dt = _now()
            old_hash = record.get("token_hash")
            self._apply_secret_rotation(record, "token_hash", secret, now_dt, effective_grace)
            self._audit(
                state,
                actor,
                "scim_token.rotate",
                "scim_token",
                token_id,
                details={
                    "grace_seconds": effective_grace,
                    "grace_expires_at": _grace_expires_at(record, now_dt),
                    "previous_token_id": (
                        old_hash.split(":")[-1][:8] if isinstance(old_hash, str) else None
                    ),
                },
            )
            result = _public_scim_token(record, now_dt)
            result["token"] = secret
            return result

        return self._atomic(_mutate)

    def revoke_scim_token(self, actor: AdminPrincipal, token_id: str) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = state.get("scim_tokens", {}).get(token_id)
            if record is None:
                raise ControlPlaneNotFoundError("SCIM token not found")
            if record.get("status") != "revoked":
                record["status"] = "revoked"
                record["revoked_at"] = self._now_iso()
                record["updated_at"] = self._now_iso()
                record["previous_hashes"] = []
                self._audit(state, actor, "scim_token.revoke", "scim_token", token_id)
            return _public_scim_token(record, _now())

        return self._atomic(_mutate)

    def authenticate_scim_token(self, token: str) -> dict[str, Any] | None:
        candidates = self._secret_candidates(token)
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            record, matched, matched_grace = _match_record_hash(
                state.get("scim_tokens", {}).values(),
                "token_hash",
                candidates,
                now,
                include_grace=True,
            )
        if record is None:
            return None
        if _scim_token_effective_status(record, now) != "active":
            return None
        if not matched_grace and matched is not None and matched != candidates[0]:
            self._upgrade_stored_hash(
                "scim_tokens",
                "token_hash",
                str(record.get("id")),
                str(record.get("token_hash") or ""),
                candidates[0],
            )
        return _public_scim_token(record, now)

    def _scim_actor(self, token: dict[str, Any]) -> AdminPrincipal:
        return AdminPrincipal(
            kind="scim_token",
            id=str(token.get("id")),
            label=str(token.get("name") or token.get("id")),
            scopes=frozenset({"scim:provision"}),
            session=False,
        )

    def scim_create_user(self, token: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        parsed = _parse_scim_user_payload(payload, require_all=True)
        actor = self._scim_actor(token)
        now = self._now_iso()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            for existing in state["users"].values():
                if existing.get("email") == parsed["email"]:
                    raise EmailTakenError("a user with this email already exists")
                if (
                    parsed.get("external_id")
                    and existing.get("scim_external_id") == parsed["external_id"]
                ):
                    raise EmailTakenError("a user with this externalId already exists")
            user = {
                "id": _new_id("usr"),
                "email": parsed["email"],
                "name": parsed.get("name") or parsed["email"].split("@")[0],
                "status": "active" if parsed["active"] else "disabled",
                "managed_by": "scim",
                "scim_external_id": parsed.get("external_id"),
                "scim_user_name": parsed["user_name"],
                "scim_given_name": parsed.get("given_name"),
                "scim_family_name": parsed.get("family_name"),
                "scim_active": bool(parsed["active"]),
                "created_at": now,
                "updated_at": now,
            }
            if not parsed["active"]:
                user["disable_hold"] = _new_disable_hold(
                    reason="scim_created_inactive", actor_id=actor.id, now=now
                )
            state["users"][user["id"]] = user
            self._audit(
                state,
                actor,
                "scim.user.create",
                "user",
                user["id"],
                details={
                    "email": user["email"],
                    "active": parsed["active"],
                    "external_id": user.get("scim_external_id"),
                },
            )
            return _scim_user_resource(user, state)

        return self._atomic(_mutate)

    def scim_list_users(
        self,
        *,
        filter_expr: str | None = None,
        start_index: int = 1,
        count: int = 100,
    ) -> dict[str, Any]:
        attr, value = _parse_scim_filter(filter_expr)
        if start_index < 1:
            raise ControlPlaneValidationError("startIndex must be >= 1")
        if count < 0 or count > 500:
            raise ControlPlaneValidationError("count must be between 0 and 500")
        with _STATE_LOCK:
            state = self._load()
            users = sorted(
                state["users"].values(),
                key=lambda item: (str(item.get("created_at")), str(item.get("id"))),
            )
            matched = [
                _scim_user_resource(user, state)
                for user in users
                if _scim_user_matches(user, attr, value)
            ]
        total = len(matched)
        page = matched[start_index - 1 : start_index - 1 + count] if count else []
        return _scim_list_response(page, total, start_index)

    def scim_get_user(self, user_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            user = state["users"].get(user_id)
            if user is None:
                raise ControlPlaneNotFoundError("user not found")
            return _scim_user_resource(user, state)

    def scim_update_user(
        self,
        token: dict[str, Any],
        user_id: str,
        payload: dict[str, Any],
        *,
        patch: bool = False,
    ) -> dict[str, Any]:
        actor = self._scim_actor(token)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = state["users"].get(user_id)
            if user is None:
                raise ControlPlaneNotFoundError("user not found")
            if user.get("managed_by") != "scim":
                raise ControlPlaneValidationError("user is not managed by SCIM")
            if patch:
                updates = _apply_scim_user_patch(payload, user)
            else:
                parsed = _parse_scim_user_payload(payload, require_all=True)
                updates = {
                    "email": parsed["email"],
                    "user_name": parsed["user_name"],
                    "external_id": parsed.get("external_id"),
                    "name": parsed.get("name"),
                    "given_name": parsed.get("given_name"),
                    "family_name": parsed.get("family_name"),
                    "active": parsed["active"],
                }
            return self._apply_scim_user_updates(state, actor, user, updates, now=self._now_iso())

        return self._atomic(_mutate)

    def scim_deactivate_user(self, token: dict[str, Any], user_id: str) -> dict[str, Any]:
        return self._scim_set_active(token, user_id, False)

    def _scim_set_active(self, token: dict[str, Any], user_id: str, active: bool) -> dict[str, Any]:
        actor = self._scim_actor(token)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = state["users"].get(user_id)
            if user is None:
                raise ControlPlaneNotFoundError("user not found")
            if user.get("managed_by") != "scim":
                raise ControlPlaneValidationError("user is not managed by SCIM")
            return self._apply_scim_user_updates(
                state, actor, user, {"active": active}, now=self._now_iso()
            )

        return self._atomic(_mutate)

    def _apply_scim_user_updates(
        self,
        state: dict[str, Any],
        actor: AdminPrincipal,
        user: dict[str, Any],
        updates: dict[str, Any],
        *,
        now: str,
    ) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        if "email" in updates and updates["email"] is not None:
            email = _require_email(updates["email"])
            if email != user.get("email"):
                for other in state["users"].values():
                    if other.get("id") != user.get("id") and other.get("email") == email:
                        raise EmailTakenError("a user with this email already exists")
                changes["email"] = {"from": user.get("email"), "to": email}
                user["email"] = email
        if updates.get("user_name") is not None:
            user_name = _string(updates["user_name"], "userName")
            if user_name != user.get("scim_user_name"):
                changes["userName"] = {"from": user.get("scim_user_name"), "to": user_name}
                user["scim_user_name"] = user_name
        if "external_id" in updates:
            ext = updates.get("external_id")
            if ext != user.get("scim_external_id"):
                if ext:
                    for other in state["users"].values():
                        if (
                            other.get("id") != user.get("id")
                            and other.get("scim_external_id") == ext
                        ):
                            raise EmailTakenError("a user with this externalId already exists")
                changes["externalId"] = {"from": user.get("scim_external_id"), "to": ext}
                user["scim_external_id"] = ext
        if updates.get("name") is not None and updates["name"] != user.get("name"):
            changes["name"] = {"from": user.get("name"), "to": updates["name"]}
            user["name"] = updates["name"]
        if "given_name" in updates and updates["given_name"] != user.get("scim_given_name"):
            user["scim_given_name"] = updates["given_name"]
            changes["givenName"] = {"from": None, "to": updates["given_name"]}
        if "family_name" in updates and updates["family_name"] != user.get("scim_family_name"):
            user["scim_family_name"] = updates["family_name"]
            changes["familyName"] = {"from": None, "to": updates["family_name"]}
        if updates.get("active") is not None:
            active = bool(updates["active"])
            if active != bool(user.get("scim_active", user.get("status") == "active")):
                changes["active"] = {
                    "from": bool(user.get("scim_active", user.get("status") == "active")),
                    "to": active,
                }
            user["scim_active"] = active
            if not active:
                user["status"] = "disabled"
                hold = user.get("disable_hold")
                if not isinstance(hold, dict) or not hold.get("active"):
                    user["disable_hold"] = _new_disable_hold(
                        reason="scim_disable", actor_id=actor.id, now=now
                    )
                    changes["disable_hold"] = {"from": None, "to": "active"}
                else:
                    changes["disable_hold"] = {"from": "active", "to": "active"}
            else:
                hold = user.get("disable_hold")
                if isinstance(hold, dict) and hold.get("active"):
                    # The hold survives IdP re-activation until explicitly released.
                    user["status"] = "disabled"
                    changes["disable_hold"] = {"from": "active", "to": "active (held)"}
                else:
                    user["status"] = "active"
        user["updated_at"] = now
        self._audit(state, actor, "scim.user.update", "user", user["id"], details=changes)
        return _scim_user_resource(user, state)

    def release_user_disable_hold(self, actor: AdminPrincipal, user_id: str) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            user = state["users"].get(user_id)
            if user is None:
                raise ControlPlaneNotFoundError("user not found")
            hold = user.get("disable_hold")
            if not isinstance(hold, dict) or not hold.get("active"):
                raise ControlPlaneValidationError("user has no active disable hold")
            now = self._now_iso()
            hold["active"] = False
            hold["released_at"] = now
            hold["released_by"] = actor.id
            if user.get("scim_active") is False:
                user["status"] = "disabled"
            else:
                user["status"] = "active"
            user["updated_at"] = now
            self._audit(
                state,
                actor,
                "user.disable_hold.release",
                "user",
                user_id,
                details={"hold_id": hold.get("id"), "status": user["status"]},
            )
            return dict(user)

        return self._atomic(_mutate)

    def list_disable_holds(self, *, active: bool | None = None) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            items = []
            for user in state["users"].values():
                hold = user.get("disable_hold")
                if not isinstance(hold, dict):
                    continue
                is_active = bool(hold.get("active"))
                if active is not None and is_active != active:
                    continue
                items.append(
                    {
                        "user_id": user["id"],
                        "email": user.get("email"),
                        "status": user.get("status"),
                        "managed_by": user.get("managed_by"),
                        "hold": dict(hold),
                    }
                )
        items.sort(key=lambda item: str(item["user_id"]))
        return {"disable_holds": items}

    def scim_create_group(self, token: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        parsed = _parse_scim_group_payload(payload, require_all=True)
        actor = self._scim_actor(token)
        now = self._now_iso()
        group_id = _new_id("grp")

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            member_ids = _resolve_scim_group_members(state, parsed["members"])
            _validate_scim_group_role(state, parsed, allow_missing_workspace=False)
            group = {
                "id": group_id,
                "display_name": parsed["display_name"],
                "external_id": parsed.get("external_id"),
                "member_ids": member_ids,
                "role": parsed.get("role"),
                "workspace_id": parsed.get("workspace_id"),
                "default_budget": parsed.get("default_budget"),
                "budget_id": None,
                "managed_by": "scim",
                "created_at": now,
                "updated_at": now,
            }
            state.setdefault("scim_groups", {})[group["id"]] = group
            self._sync_scim_group_state(state, actor, group, [], member_ids, now)
            self._sync_scim_group_budget(state, actor, group)
            self._audit(
                state,
                actor,
                "scim.group.create",
                "scim_group",
                group["id"],
                details={
                    "display_name": group["display_name"],
                    "role": group.get("role"),
                    "workspace_id": group.get("workspace_id"),
                    "members": member_ids,
                },
            )
            return _scim_group_resource(group, state)

        return self._atomic(_mutate)

    def scim_list_groups(
        self,
        *,
        filter_expr: str | None = None,
        start_index: int = 1,
        count: int = 100,
    ) -> dict[str, Any]:
        attr, value = _parse_scim_filter(filter_expr)
        if start_index < 1:
            raise ControlPlaneValidationError("startIndex must be >= 1")
        if count < 0 or count > 500:
            raise ControlPlaneValidationError("count must be between 0 and 500")
        with _STATE_LOCK:
            state = self._load()
            groups = sorted(
                state.get("scim_groups", {}).values(),
                key=lambda item: (str(item.get("created_at")), str(item.get("id"))),
            )
            matched = [
                _scim_group_resource(group, state)
                for group in groups
                if _scim_group_matches(group, attr, value)
            ]
        total = len(matched)
        page = matched[start_index - 1 : start_index - 1 + count] if count else []
        return _scim_list_response(page, total, start_index)

    def scim_get_group(self, group_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            group = state.get("scim_groups", {}).get(group_id)
            if group is None:
                raise ControlPlaneNotFoundError("group not found")
            return _scim_group_resource(group, state)

    def scim_update_group(
        self,
        token: dict[str, Any],
        group_id: str,
        payload: dict[str, Any],
        *,
        patch: bool = False,
    ) -> dict[str, Any]:
        actor = self._scim_actor(token)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            group = state.get("scim_groups", {}).get(group_id)
            if group is None:
                raise ControlPlaneNotFoundError("group not found")
            if patch:
                parsed = _apply_scim_group_patch(payload, group, state)
                for key, value in parsed.items():
                    group[key] = value
            else:
                parsed = _parse_scim_group_payload(payload, require_all=True)
                group["display_name"] = parsed["display_name"]
                group["external_id"] = parsed.get("external_id")
                group["role"] = parsed.get("role")
                group["workspace_id"] = parsed.get("workspace_id")
                group["default_budget"] = parsed.get("default_budget")
                parsed["members"] = parsed["members"]
            old_members = _resolve_scim_group_members(state, group.get("member_ids") or [])
            new_members = _resolve_scim_group_members(state, parsed["members"])
            _validate_scim_group_role(state, group, allow_missing_workspace=False)
            group["member_ids"] = new_members
            group["updated_at"] = self._now_iso()
            self._sync_scim_group_state(
                state, actor, group, old_members, new_members, group["updated_at"]
            )
            self._sync_scim_group_budget(state, actor, group)
            self._audit(
                state,
                actor,
                "scim.group.update",
                "scim_group",
                group_id,
                details={
                    "display_name": group.get("display_name"),
                    "added_members": sorted(set(new_members) - set(old_members)),
                    "removed_members": sorted(set(old_members) - set(new_members)),
                },
            )
            return _scim_group_resource(group, state)

        return self._atomic(_mutate)

    def scim_delete_group(self, token: dict[str, Any], group_id: str) -> None:
        actor = self._scim_actor(token)

        def _mutate(state: dict[str, Any]) -> None:
            group = state.get("scim_groups", {}).get(group_id)
            if group is None:
                raise ControlPlaneNotFoundError("group not found")
            old_members = list(group.get("member_ids") or [])
            self._sync_scim_group_state(state, actor, group, old_members, [], self._now_iso())
            self._sync_scim_group_budget(state, actor, group, delete=True)
            state["scim_groups"].pop(group_id, None)
            self._audit(state, actor, "scim.group.delete", "scim_group", group_id)

        self._atomic(_mutate)

    def _sync_scim_group_state(
        self,
        state: dict[str, Any],
        actor: AdminPrincipal,
        group: dict[str, Any],
        old_members: list[str],
        new_members: list[str],
        now: str,
    ) -> None:
        group_id = str(group["id"])
        affected = set(old_members) | set(new_members)
        for user_id in affected:
            user = state["users"].get(user_id)
            if user is None:
                continue
            group_ids = [gid for gid in user.get("scim_group_ids", []) if gid != group_id]
            if user_id in new_members:
                group_ids.append(group_id)
            user["scim_group_ids"] = sorted(set(group_ids))
            _refresh_user_groups(state, user)
            user["updated_at"] = now
        role = group.get("role")
        workspace_id = group.get("workspace_id")
        if role:
            scope = "workspace" if workspace_id else "org"
            desired = {user_id: (scope, str(role), workspace_id) for user_id in new_members}
        else:
            desired = {}
        for assignment in state["role_assignments"].values():
            if assignment.get("group_id") != group_id:
                continue
            if _assignment_active(assignment, _now()):
                key = str(assignment.get("user_id"))
                match = desired.get(key)
                if match is None or (
                    match[0] != assignment.get("scope")
                    or match[1] != assignment.get("role")
                    or match[2] != assignment.get("workspace_id")
                ):
                    assignment["revoked_at"] = now
                    assignment["updated_at"] = now
                    if assignment.get("scope") == "org" and assignment.get("role") in {
                        "owner",
                        "admin",
                    }:
                        self._audit(
                            state,
                            actor,
                            "role.revoke",
                            "role_assignment",
                            assignment.get("id"),
                            details={
                                "user_id": assignment.get("user_id"),
                                "role": assignment.get("role"),
                                "source": f"scim_group:{group_id}",
                            },
                        )
        existing_active = set()
        for assignment in state["role_assignments"].values():
            if (
                assignment.get("group_id") == group_id
                and _assignment_active(assignment, _now())
                and assignment.get("revoked_at") is None
            ):
                existing_active.add(str(assignment.get("user_id")))
        for user_id, (scope, role_value, ws_id) in desired.items():
            if user_id in existing_active:
                continue
            record = _create_role_record(
                state,
                user_id,
                role=role_value,
                scope=scope,
                workspace_id=ws_id,
                expires_at=None,
                created_by=f"scim_group:{group_id}",
                now=now,
            )
            state["role_assignments"][record["id"]]["group_id"] = group_id
            self._audit(
                state,
                actor,
                "role.assign",
                "role_assignment",
                record["id"],
                details={
                    "user_id": user_id,
                    "role": role_value,
                    "scope": scope,
                    "workspace_id": ws_id,
                    "source": f"scim_group:{group_id}",
                },
            )

    def _sync_scim_group_budget(
        self,
        state: dict[str, Any],
        actor: AdminPrincipal,
        group: dict[str, Any],
        *,
        delete: bool = False,
    ) -> None:
        from opengateway.budgets import (
            create_budget,
            delete_budget,
            get_budget,
            update_budget,
        )

        budget_id = group.get("budget_id") or f"bgt_scim_{group['id']}"
        spec = group.get("default_budget")
        if delete or not spec:
            if group.get("budget_id"):
                with contextlib.suppress(Exception):
                    delete_budget(str(group["budget_id"]))
                group["budget_id"] = None
            return
        existing = get_budget(budget_id)
        try:
            if existing is None:
                create_budget(
                    scope="group",
                    target=str(group["id"]),
                    limit_usd=float(spec["limit_usd"]),
                    window=str(spec.get("window") or "total"),
                    on_limit=str(spec.get("on_limit") or "refuse"),
                    unknown_price=spec.get("unknown_price"),
                    thresholds=spec.get("thresholds"),
                    budget_id=budget_id,
                    metadata={
                        "scim_group_id": group["id"],
                        "display_name": group.get("display_name"),
                    },
                )
            else:
                update_budget(
                    budget_id,
                    limit_usd=float(spec["limit_usd"]),
                    window=str(spec.get("window") or existing.window),
                    on_limit=str(spec.get("on_limit") or existing.on_limit),
                    unknown_price=spec.get("unknown_price"),
                    thresholds=spec.get("thresholds"),
                    target=str(group["id"]),
                )
        except Exception as exc:
            raise ControlPlaneValidationError(f"invalid group default budget: {exc}") from exc
        group["budget_id"] = budget_id
        self._audit(
            state,
            actor,
            "scim.group.budget",
            "scim_group",
            group["id"],
            details={"budget_id": budget_id, "budget": spec},
        )

    # ── Audit ────────────────────────────────────────────────────────────

    def list_audit_events(
        self,
        *,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        allowed_workspace_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            items = []
            for event in state.get("audit", []):
                if allowed_workspace_ids is not None:
                    event_workspace = event.get("workspace_id")
                    if event_workspace is None:
                        details = event.get("details")
                        if isinstance(details, dict):
                            event_workspace = details.get("workspace_id")
                    if event_workspace not in allowed_workspace_ids:
                        continue
                if action is not None and event.get("action") != action:
                    continue
                if target_type is not None and event.get("target_type") != target_type:
                    continue
                if target_id is not None and event.get("target_id") != target_id:
                    continue
                actor = event.get("actor") or {}
                if actor_id is not None and actor.get("id") != actor_id:
                    continue
                items.append(dict(event))
        items.sort(key=lambda item: (str(item.get("timestamp")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"events": page, "next_cursor": next_cursor}


# ── Pure helper functions ───────────────────────────────────────────────────


def _empty_policy() -> dict[str, Any]:
    return {
        "model_allowlist": None,
        "provider_allowlist": None,
        "max_budget": None,
        "max_cost_usd": None,
        "rpm_limit": None,
        "tpm_limit": None,
        "max_key_lifetime_days": None,
    }


def normalize_workspace_role(role: str) -> str:
    if not isinstance(role, str) or not role.strip():
        raise ControlPlaneValidationError("role must be a string")
    cleaned = role.strip()
    if cleaned in WORKSPACE_ROLE_SCOPES:
        return cleaned
    alias = WORKSPACE_ROLE_ALIASES.get(cleaned)
    if alias is not None:
        return alias
    raise ControlPlaneValidationError(f"workspace role must be one of {', '.join(WORKSPACE_ROLES)}")


def _require_email(email: Any) -> str:
    cleaned = _string(email, "email", max_length=320).lower()
    if "@" not in cleaned or cleaned.startswith("@") or cleaned.endswith("@"):
        raise ControlPlaneValidationError("email is not valid")
    return cleaned


def _resolve_expiry(
    *, expires_at: str | None, lifetime_days: int | None, now: datetime
) -> str | None:
    if expires_at is not None and lifetime_days is not None:
        raise ControlPlaneValidationError("expires_at and lifetime_days are mutually exclusive")
    if expires_at is not None:
        return _normalise_timestamp(expires_at)
    if lifetime_days is not None:
        if (
            isinstance(lifetime_days, bool)
            or not isinstance(lifetime_days, int)
            or lifetime_days < 1
        ):
            raise ControlPlaneValidationError("lifetime_days must be a positive integer")
        return _iso(now + timedelta(days=lifetime_days))
    return None


def _assignment_active(assignment: dict[str, Any], now: datetime) -> bool:
    if assignment.get("revoked_at") is not None:
        return False
    expires = assignment.get("expires_at")
    if expires is None:
        return True
    return _parse_timestamp(str(expires)) > now


def _create_role_record(
    state: dict[str, Any],
    user_id: str,
    *,
    role: str,
    scope: str,
    workspace_id: str | None,
    expires_at: str | None,
    created_by: str,
    now: str,
) -> dict[str, Any]:
    assignment = {
        "id": _new_id("role"),
        "user_id": user_id,
        "role": role,
        "scope": scope,
        "workspace_id": workspace_id,
        "expires_at": expires_at,
        "created_at": now,
        "updated_at": now,
        "created_by": created_by,
        "revoked_at": None,
    }
    state["role_assignments"][assignment["id"]] = assignment
    return dict(assignment)


def _key_effective_status(key: dict[str, Any], now: datetime) -> str:
    if key.get("status") == "revoked" or key.get("revoked_at") is not None:
        return "revoked"
    expires = key.get("expires_at")
    if expires is not None and _parse_timestamp(str(expires)) <= now:
        return "expired"
    if key.get("status") == "disabled":
        return "disabled"
    return "active"


def _admin_key_effective_status(record: dict[str, Any], now: datetime) -> str:
    if record.get("status") == "revoked" or record.get("revoked_at") is not None:
        return "revoked"
    expires = record.get("expires_at")
    if expires is not None and _parse_timestamp(str(expires)) <= now:
        return "expired"
    if record.get("status") == "disabled":
        return "disabled"
    return "active"


def _invite_status(invite: dict[str, Any], now: datetime) -> str:
    stored = str(invite.get("status") or "pending")
    if stored != "pending":
        return stored
    expires = invite.get("expires_at")
    if expires is not None and _parse_timestamp(str(expires)) <= now:
        return "expired"
    return "pending"


def _tightest_int(current: Any, incoming: Any) -> int | None:
    if incoming is None:
        return int(current) if current is not None else None
    if current is None:
        return int(incoming)
    return int(min(int(current), int(incoming)))


def _is_key_model_restriction(old: list[str] | None, new: list[str] | None) -> bool:
    if old is None:
        return new is not None
    if new is None:
        return False
    return not set(old) <= set(new)


def _has_reducing_change(changes: list[dict[str, Any]]) -> bool:
    for change in changes:
        field = change.get("field")
        old = change.get("from")
        new = change.get("to")
        if field in _BUDGET_FIELDS or field in _LIMIT_FIELDS:
            if _is_lowering(old, new):
                return True
        elif field == "expires_at":
            if _is_allowed_time_shortened(old, new):
                return True
        elif field in {"model_allowlist", "provider_allowlist", "models"}:
            if _allowlist_narrowed(old, new):
                return True
        elif field == "status" and new in {"paused", "archived"}:
            return True
    return False


def _allowlist_narrowed(old: Any, new: Any) -> bool:
    if old == new:
        return False
    if new is None:
        return False
    if old is None:
        return True
    if not isinstance(old, list) or not isinstance(new, list):
        return False
    return bool(set(old) - set(new))


def _public_key(key: dict[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "id": key.get("id"),
        "workspace_id": key.get("workspace_id"),
        "name": key.get("name"),
        "kind": key.get("kind"),
        "owner_user_id": key.get("owner_user_id"),
        "fingerprint": key.get("fingerprint"),
        "status": _key_effective_status(key, now),
        "models": key.get("models"),
        "max_budget": key.get("max_budget"),
        "budget_used": key.get("budget_used", 0.0),
        "max_cost_usd": key.get("max_cost_usd"),
        "rpm_limit": key.get("rpm_limit"),
        "tpm_limit": key.get("tpm_limit"),
        "expires_at": key.get("expires_at"),
        "created_at": key.get("created_at"),
        "updated_at": key.get("updated_at"),
        "rotated_at": key.get("rotated_at"),
        "revoked_at": key.get("revoked_at"),
        "created_by": key.get("created_by"),
        "grace_expires_at": _grace_expires_at(key, now),
        "auto_rotate": bool(key.get("auto_rotate", False)),
        "rotation_interval_days": key.get("rotation_interval_days"),
        "next_rotation_at": key.get("next_rotation_at"),
    }


def _public_device(record: dict[str, Any], now: datetime) -> dict[str, Any]:
    status = str(record.get("status") or "pending")
    if status == "pending" and _parse_timestamp(str(record["expires_at"])) <= now:
        status = "expired"
    approved_expires = record.get("approved_expires_at")
    if status == "approved" and approved_expires:
        try:
            if _parse_timestamp(str(approved_expires)) <= now:
                status = "expired"
        except ControlPlaneValidationError:
            status = "expired"
    result = {
        "id": record.get("id"),
        "user_code": record.get("user_code"),
        "client_name": record.get("client_name"),
        "preset": record.get("preset"),
        "scopes": record.get("scopes"),
        "workspace_id": record.get("workspace_id"),
        "status": status,
        "created_at": record.get("created_at"),
        "expires_at": record.get("expires_at"),
        "approved_at": record.get("approved_at"),
        "approved_by": record.get("approved_by"),
        "admin_key_id": record.get("admin_key_id"),
    }
    return result


def _public_admin_key(record: dict[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "name": record.get("name"),
        "preset": record.get("preset"),
        "scopes": list(record.get("scopes") or []),
        "workspace_id": record.get("workspace_id"),
        "fingerprint": record.get("fingerprint"),
        "status": _admin_key_effective_status(record, now),
        "expires_at": record.get("expires_at"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "rotated_at": record.get("rotated_at"),
        "revoked_at": record.get("revoked_at"),
        "created_by": record.get("created_by"),
        "grace_expires_at": _grace_expires_at(record, now),
    }


def _public_invite(invite: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": invite.get("id"),
        "email": invite.get("email"),
        "name": invite.get("name"),
        "org_role": invite.get("org_role"),
        "workspace_id": invite.get("workspace_id"),
        "workspace_role": invite.get("workspace_role"),
        "status": invite.get("status"),
        "created_at": invite.get("created_at"),
        "expires_at": invite.get("expires_at"),
        "accepted_at": invite.get("accepted_at"),
        "revoked_at": invite.get("revoked_at"),
        "created_by": invite.get("created_by"),
    }


def _public_session(session: dict[str, Any], now: datetime) -> dict[str, Any]:
    status = "active"
    if session.get("revoked_at") is not None:
        status = "revoked"
    elif _parse_timestamp(str(session.get("expires_at"))) <= now:
        status = "expired"
    return {
        "id": session.get("id"),
        "user_id": session.get("user_id"),
        "status": status,
        "created_at": session.get("created_at"),
        "expires_at": session.get("expires_at"),
        "revoked_at": session.get("revoked_at"),
    }


# ── SSO and SCIM pure helpers ───────────────────────────────────────────────

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
SCIM_EXTENSION_USER = "urn:opengateway:params:scim:schemas:extension:user:1.0:User"
SCIM_EXTENSION_GROUP = "urn:opengateway:params:scim:schemas:extension:group:1.0:Group"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def _new_disable_hold(*, reason: str, actor_id: str, now: str) -> dict[str, Any]:
    return {
        "id": _new_id("hold"),
        "active": True,
        "reason": reason,
        "created_at": now,
        "created_by": actor_id,
        "released_at": None,
        "released_by": None,
    }


def _refresh_user_groups(state: dict[str, Any], user: dict[str, Any]) -> None:
    groups: list[str] = []
    for name in user.get("oidc_groups") or []:
        if isinstance(name, str) and name and name not in groups:
            groups.append(name)
    scim_groups = state.get("scim_groups", {})
    for group_id in user.get("scim_group_ids") or []:
        group = scim_groups.get(group_id)
        if group is None:
            continue
        for value in (str(group["id"]), str(group.get("display_name") or "")):
            if value and value not in groups:
                groups.append(value)
    user["groups"] = sorted(groups)


def _sync_source_roles(
    state: dict[str, Any],
    user_id: str,
    desired: list[tuple[str, str, str | None]],
    *,
    source_prefix: str,
    created_by: str,
    actor: AdminPrincipal,
    now: str,
    audit: Any,
) -> None:
    desired_set = set(desired)
    existing_active: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for assignment in state["role_assignments"].values():
        if assignment.get("user_id") != user_id:
            continue
        if not _assignment_active(assignment, _now()):
            continue
        key = (
            str(assignment.get("scope")),
            str(assignment.get("role")),
            assignment.get("workspace_id"),
        )
        existing_active[key] = assignment
        if not str(assignment.get("created_by") or "").startswith(source_prefix):
            continue
        if key not in desired_set:
            assignment["revoked_at"] = now
            assignment["updated_at"] = now
            if assignment.get("scope") == "org" and assignment.get("role") in {"owner", "admin"}:
                audit(
                    state,
                    actor,
                    "role.revoke",
                    "role_assignment",
                    assignment.get("id"),
                    details={
                        "user_id": user_id,
                        "role": assignment.get("role"),
                        "source": created_by,
                    },
                )
    for scope, role, workspace_id in sorted(
        desired_set, key=lambda item: (item[0], item[1], item[2] or "")
    ):
        if (scope, role, workspace_id) in existing_active:
            continue
        if scope == "workspace":
            workspace = state.get("workspaces", {}).get(workspace_id)
            if workspace is None:
                continue
        record = _create_role_record(
            state,
            user_id,
            role=role,
            scope=scope,
            workspace_id=workspace_id,
            expires_at=None,
            created_by=created_by,
            now=now,
        )
        audit(
            state,
            actor,
            "role.assign",
            "role_assignment",
            record["id"],
            details={
                "user_id": user_id,
                "role": role,
                "scope": scope,
                "workspace_id": workspace_id,
                "source": created_by,
            },
        )


def _public_scim_token(record: dict[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "name": record.get("name"),
        "fingerprint": record.get("fingerprint"),
        "status": _scim_token_effective_status(record, now),
        "expires_at": record.get("expires_at"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "rotated_at": record.get("rotated_at"),
        "revoked_at": record.get("revoked_at"),
        "created_by": record.get("created_by"),
        "grace_expires_at": _grace_expires_at(record, now),
    }


def _scim_token_effective_status(record: dict[str, Any], now: datetime) -> str:
    if record.get("status") == "revoked" or record.get("revoked_at") is not None:
        return "revoked"
    expires = record.get("expires_at")
    if expires is not None and _parse_timestamp(str(expires)) <= now:
        return "expired"
    return "active"


def _scim_bool(value: Any, field: str = "active") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise ControlPlaneValidationError(f"{field} must be a boolean")


def _parse_scim_user_payload(payload: dict[str, Any], *, require_all: bool) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ControlPlaneValidationError("SCIM User payload must be an object")
    emails = payload.get("emails")
    email_value: Any = None
    if isinstance(emails, list):
        primary = None
        for item in emails:
            if isinstance(item, dict) and item.get("value"):
                if item.get("primary") is True:
                    primary = item.get("value")
                    break
                if primary is None:
                    primary = item.get("value")
        email_value = primary
    elif isinstance(emails, dict):
        email_value = emails.get("value")
    user_name_raw = payload.get("userName")
    if user_name_raw is None and email_value is not None:
        user_name_raw = email_value
    if user_name_raw is None and not require_all:
        user_name_raw = payload.get("userName")
    if not isinstance(user_name_raw, str) or not user_name_raw.strip():
        raise ControlPlaneValidationError("SCIM userName is required")
    user_name = user_name_raw.strip()
    if email_value is None and "@" in user_name:
        email_value = user_name
    if not isinstance(email_value, str) or not email_value.strip():
        raise ControlPlaneValidationError("SCIM User requires an email address")
    email = _require_email(email_value)
    name_obj = payload.get("name")
    given: str | None = None
    family: str | None = None
    formatted: str | None = None
    if isinstance(name_obj, dict):
        raw_given = name_obj.get("givenName")
        raw_family = name_obj.get("familyName")
        raw_formatted = name_obj.get("formatted")
        given = str(raw_given).strip() if isinstance(raw_given, str) and raw_given.strip() else None
        family = (
            str(raw_family).strip() if isinstance(raw_family, str) and raw_family.strip() else None
        )
        formatted = (
            str(raw_formatted).strip()
            if isinstance(raw_formatted, str) and raw_formatted.strip()
            else None
        )
    display_name = payload.get("displayName")
    name = (
        str(display_name).strip()
        if isinstance(display_name, str) and display_name.strip()
        else (formatted or " ".join(part for part in (given, family) if part) or None)
    )
    external_id = payload.get("externalId")
    if external_id is not None:
        if not isinstance(external_id, str) or not external_id.strip():
            raise ControlPlaneValidationError("externalId must be a non-empty string")
        external_id = external_id.strip()
    active_raw = payload.get("active", True)
    active = _scim_bool(active_raw, "active")
    return {
        "email": email,
        "user_name": user_name,
        "external_id": external_id,
        "name": name,
        "given_name": given,
        "family_name": family,
        "active": active,
    }


def _apply_scim_user_patch(payload: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ControlPlaneValidationError("SCIM PatchOp payload must be an object")
    operations = payload.get("Operations", payload.get("operations"))
    if not isinstance(operations, list):
        raise ControlPlaneValidationError("SCIM PatchOp requires an Operations array")
    updates: dict[str, Any] = {}
    current_name = user.get("name") or ""
    for operation in operations:
        if not isinstance(operation, dict):
            raise ControlPlaneValidationError("SCIM PatchOp operation must be an object")
        op = str(operation.get("op") or "").strip().lower()
        if op not in {"add", "replace", "remove"}:
            raise ControlPlaneValidationError(f"unsupported SCIM patch op: {op}")
        path = operation.get("path")
        value = operation.get("value")
        if path is None or str(path).strip() == "":
            if not isinstance(value, dict):
                raise ControlPlaneValidationError("pathless SCIM patch requires an object value")
            for key, item in value.items():
                _apply_scim_user_patch_field(updates, str(key), item, op, user, current_name)
            continue
        field = str(path).strip()
        _apply_scim_user_patch_field(updates, field, value, op, user, current_name)
    return updates


def _apply_scim_user_patch_field(
    updates: dict[str, Any],
    field: str,
    value: Any,
    op: str,
    user: dict[str, Any],
    current_name: str,
) -> None:
    normalized = field.strip().lower()
    compact = normalized.replace(" ", "")
    if compact == "active":
        if op == "remove":
            updates["active"] = False
        else:
            updates["active"] = _scim_bool(value, "active")
        return
    if compact == "username":
        if op == "remove":
            raise ControlPlaneValidationError("userName cannot be removed")
        if not isinstance(value, str) or not value.strip():
            raise ControlPlaneValidationError("userName must be a non-empty string")
        updates["user_name"] = value.strip()
        if "@" in value:
            updates["email"] = value.strip()
        return
    if compact == "externalid":
        if op == "remove":
            updates["external_id"] = None
        elif not isinstance(value, str) or not value.strip():
            raise ControlPlaneValidationError("externalId must be a non-empty string")
        else:
            updates["external_id"] = value.strip()
        return
    if compact == "displayname":
        if op == "remove":
            updates["name"] = ""
        elif not isinstance(value, str):
            raise ControlPlaneValidationError("displayName must be a string")
        else:
            updates["name"] = value.strip()
        return
    if compact in {"name.givenname", "name.familyname", "name.formatted"}:
        if op == "remove":
            value = None
        elif not isinstance(value, str):
            raise ControlPlaneValidationError(f"{field} must be a string")
        else:
            value = value.strip()
        if compact == "name.givenname":
            updates["given_name"] = value
        elif compact == "name.familyname":
            updates["family_name"] = value
        else:
            updates["name"] = value or current_name
        return
    if compact.startswith("name[") or compact == "name":
        if isinstance(value, dict):
            for key, item in value.items():
                _apply_scim_user_patch_field(updates, f"name.{key}", item, op, user, current_name)
            return
        raise ControlPlaneValidationError(f"unsupported SCIM patch path: {field}")
    if compact.startswith("emails"):
        email_value: Any = None
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and item.get("value"):
                    email_value = item.get("value")
                    if item.get("primary") is True:
                        break
        elif isinstance(value, dict):
            email_value = value.get("value")
        elif isinstance(value, str):
            email_value = value
        if op == "remove":
            raise ControlPlaneValidationError("email cannot be removed")
        if not isinstance(email_value, str) or not email_value.strip():
            raise ControlPlaneValidationError("emails must include a value")
        updates["email"] = email_value.strip()
        return
    raise ControlPlaneValidationError(f"unsupported SCIM patch path: {field}")


def _parse_scim_filter(filter_expr: str | None) -> tuple[str | None, str | None]:
    import re

    if filter_expr is None or not str(filter_expr).strip():
        return None, None
    match = re.fullmatch(
        r'\s*([A-Za-z0-9_.]+)\s+eq\s+(?:"((?:[^"\\]|\\.)*)"|(true|false|\d+))\s*',
        str(filter_expr),
        flags=re.IGNORECASE,
    )
    if not match:
        raise ControlPlaneValidationError(
            "unsupported SCIM filter; only attr eq value is supported"
        )
    attr = match.group(1).lower()
    if match.group(2) is not None:
        value = match.group(2).replace('\\"', '"').replace("\\\\", "\\")
    else:
        value = match.group(3)
    return attr, value


def _scim_user_matches(user: dict[str, Any], attr: str | None, value: str | None) -> bool:
    if attr is None:
        return True
    expected = (value or "").casefold()
    if attr == "username":
        return str(user.get("scim_user_name") or user.get("email") or "").casefold() == expected
    if attr == "externalid":
        return str(user.get("scim_external_id") or "").casefold() == expected
    if attr in {"emails", "emails.value"}:
        return str(user.get("email") or "").casefold() == expected
    if attr in {"displayname", "name.formatted", "name"}:
        return str(user.get("name") or "").casefold() == expected
    if attr == "id":
        return str(user.get("id") or "").casefold() == expected
    if attr == "active":
        actual = user.get("status") == "active"
        return str(actual).lower() == expected
    return False


def _scim_group_matches(group: dict[str, Any], attr: str | None, value: str | None) -> bool:
    if attr is None:
        return True
    expected = (value or "").casefold()
    if attr == "displayname":
        return str(group.get("display_name") or "").casefold() == expected
    if attr == "externalid":
        return str(group.get("external_id") or "").casefold() == expected
    if attr == "id":
        return str(group.get("id") or "").casefold() == expected
    return False


def _scim_user_resource(user: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    hold = user.get("disable_hold")
    hold_public = None
    if isinstance(hold, dict):
        hold_public = {
            "id": hold.get("id"),
            "active": bool(hold.get("active")),
            "reason": hold.get("reason"),
            "createdAt": hold.get("created_at"),
            "createdBy": hold.get("created_by"),
            "releasedAt": hold.get("released_at"),
            "releasedBy": hold.get("released_by"),
        }
    groups = []
    for group in state.get("scim_groups", {}).values():
        if user.get("id") in (group.get("member_ids") or []):
            groups.append(
                {
                    "value": group["id"],
                    "display": group.get("display_name"),
                    "$ref": f"/scim/v2/Groups/{group['id']}",
                    "type": "direct",
                }
            )
    name_obj: dict[str, Any] = {}
    if user.get("name"):
        name_obj["formatted"] = user.get("name")
    if user.get("scim_given_name"):
        name_obj["givenName"] = user.get("scim_given_name")
    if user.get("scim_family_name"):
        name_obj["familyName"] = user.get("scim_family_name")
    active = user.get("status") == "active"
    return {
        "schemas": [SCIM_USER_SCHEMA, SCIM_EXTENSION_USER],
        "id": user.get("id"),
        "externalId": user.get("scim_external_id"),
        "userName": user.get("scim_user_name") or user.get("email"),
        "name": name_obj,
        "displayName": user.get("name"),
        "emails": [{"value": user.get("email"), "type": "work", "primary": True}],
        "active": active,
        "groups": groups,
        "meta": {
            "resourceType": "User",
            "created": user.get("created_at"),
            "lastModified": user.get("updated_at"),
            "location": f"/scim/v2/Users/{user.get('id')}",
        },
        SCIM_EXTENSION_USER: {
            "managedBy": user.get("managed_by") or "manual",
            "scimActive": user.get("scim_active"),
            "disableHold": hold_public,
        },
    }


def _scim_group_resource(group: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    members = []
    for user_id in group.get("member_ids") or []:
        user = state.get("users", {}).get(user_id)
        if user is None:
            continue
        members.append(
            {
                "value": user_id,
                "display": user.get("name") or user.get("email"),
                "$ref": f"/scim/v2/Users/{user_id}",
                "type": "User",
            }
        )
    extension: dict[str, Any] = {
        "role": group.get("role"),
        "workspaceId": group.get("workspace_id"),
        "defaultBudget": group.get("default_budget"),
        "budgetId": group.get("budget_id"),
    }
    return {
        "schemas": [SCIM_GROUP_SCHEMA, SCIM_EXTENSION_GROUP],
        "id": group.get("id"),
        "externalId": group.get("external_id"),
        "displayName": group.get("display_name"),
        "members": members,
        "meta": {
            "resourceType": "Group",
            "created": group.get("created_at"),
            "lastModified": group.get("updated_at"),
            "location": f"/scim/v2/Groups/{group.get('id')}",
        },
        SCIM_EXTENSION_GROUP: extension,
    }


def _scim_list_response(
    resources: list[dict[str, Any]], total: int, start_index: int
) -> dict[str, Any]:
    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": total,
        "startIndex": start_index,
        "itemsPerPage": len(resources),
        "Resources": resources,
    }


def _parse_default_budget(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ControlPlaneValidationError("defaultBudget must be an object")
    limit = value.get("limit_usd")
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or float(limit) <= 0:
        raise ControlPlaneValidationError("defaultBudget.limit_usd must be > 0")
    window = str(value.get("window") or "total").strip().lower()
    if window not in {"day", "week", "month", "total"}:
        raise ControlPlaneValidationError("defaultBudget.window must be day, week, month or total")
    on_limit = str(value.get("on_limit") or value.get("mode") or "refuse").strip().lower()
    if on_limit not in {"refuse", "alert"}:
        raise ControlPlaneValidationError("defaultBudget.on_limit must be refuse or alert")
    unknown_price = value.get("unknown_price")
    if unknown_price is not None:
        normalized_unknown = str(unknown_price).strip().lower()
        if normalized_unknown in {"refuse", "forbid"}:
            normalized_unknown = "deny"
        if normalized_unknown not in {"deny", "allow"}:
            raise ControlPlaneValidationError("defaultBudget.unknown_price must be deny or allow")
        unknown_price = normalized_unknown
    thresholds = value.get("thresholds")
    if thresholds is not None:
        if not isinstance(thresholds, list) or not all(
            isinstance(item, (int, float)) and not isinstance(item, bool) for item in thresholds
        ):
            raise ControlPlaneValidationError("defaultBudget.thresholds must be a number array")
        thresholds = [float(item) for item in thresholds]
    return {
        "limit_usd": float(limit),
        "window": window,
        "on_limit": on_limit,
        "unknown_price": unknown_price,
        "thresholds": thresholds,
    }


def _normalize_scim_group_role(role: Any, workspace_id: Any) -> tuple[str | None, str | None]:
    if role is None or (isinstance(role, str) and not role.strip()):
        if workspace_id not in (None, ""):
            raise ControlPlaneValidationError("workspaceId requires role")
        return None, None
    if not isinstance(role, str):
        raise ControlPlaneValidationError("group role must be a string")
    role = role.strip()
    if workspace_id is not None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ControlPlaneValidationError("workspaceId must be a non-empty string")
        return normalize_workspace_role(role), workspace_id.strip()
    if role in ORG_ROLES:
        return role, None
    raise ControlPlaneValidationError(
        f"group role must be an org role ({', '.join(ORG_ROLES)}) or a workspace role with workspaceId"
    )


def _parse_scim_group_payload(payload: dict[str, Any], *, require_all: bool) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ControlPlaneValidationError("SCIM Group payload must be an object")
    extension = payload.get(SCIM_EXTENSION_GROUP)
    if extension is None:
        extension = {}
    if not isinstance(extension, dict):
        raise ControlPlaneValidationError("group extension must be an object")
    display_name = payload.get("displayName")
    if not isinstance(display_name, str) or not display_name.strip():
        raise ControlPlaneValidationError("SCIM Group displayName is required")
    external_id = payload.get("externalId")
    if external_id is not None:
        if not isinstance(external_id, str) or not external_id.strip():
            raise ControlPlaneValidationError("externalId must be a non-empty string")
        external_id = external_id.strip()
    raw_members = payload.get("members") or []
    if not isinstance(raw_members, list):
        raise ControlPlaneValidationError("members must be an array")
    member_values: list[str] = []
    for item in raw_members:
        value = item.get("value") if isinstance(item, dict) else item
        if not isinstance(value, str) or not value.strip():
            raise ControlPlaneValidationError("each member must have a string value")
        member_values.append(value.strip())
    role_raw = extension.get("role", payload.get("role"))
    workspace_raw = extension.get(
        "workspaceId", extension.get("workspace_id", payload.get("workspaceId"))
    )
    role, workspace_id = _normalize_scim_group_role(role_raw, workspace_raw)
    budget_raw = extension.get(
        "defaultBudget", extension.get("default_budget", payload.get("defaultBudget"))
    )
    default_budget = _parse_default_budget(budget_raw)
    return {
        "display_name": display_name.strip(),
        "external_id": external_id,
        "members": member_values,
        "role": role,
        "workspace_id": workspace_id,
        "default_budget": default_budget,
    }


def _validate_scim_group_role(
    state: dict[str, Any],
    group: dict[str, Any],
    *,
    allow_missing_workspace: bool,
) -> None:
    workspace_id = group.get("workspace_id")
    if workspace_id and workspace_id not in state.get("workspaces", {}):
        raise ControlPlaneValidationError(f"workspace not found: {workspace_id}")
    role = group.get("role")
    if role is None and workspace_id:
        raise ControlPlaneValidationError("workspaceId requires role")
    if role and not workspace_id and role not in ORG_ROLES:
        raise ControlPlaneValidationError("workspace role requires workspaceId")


def _resolve_scim_group_members(state: dict[str, Any], raw_members: list[Any]) -> list[str]:
    resolved: list[str] = []
    for item in raw_members:
        value = item.get("value") if isinstance(item, dict) else item
        if not isinstance(value, str) or not value.strip():
            raise ControlPlaneValidationError("invalid group member value")
        cleaned = value.strip()
        user = state.get("users", {}).get(cleaned)
        if user is None:
            for candidate in state.get("users", {}).values():
                if (
                    candidate.get("email") == cleaned.lower()
                    or candidate.get("scim_user_name") == cleaned
                ):
                    user = candidate
                    break
        if user is None:
            raise ControlPlaneValidationError(f"group member user not found: {cleaned}")
        user_id = str(user["id"])
        if user_id not in resolved:
            resolved.append(user_id)
    return resolved


def _apply_scim_group_patch(
    payload: dict[str, Any], group: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ControlPlaneValidationError("SCIM PatchOp payload must be an object")
    operations = payload.get("Operations", payload.get("operations"))
    if not isinstance(operations, list):
        raise ControlPlaneValidationError("SCIM PatchOp requires an Operations array")
    data: dict[str, Any] = {
        "displayName": group.get("display_name"),
        "externalId": group.get("external_id"),
        "members": list(group.get("member_ids") or []),
        "role": group.get("role"),
        "workspaceId": group.get("workspace_id"),
        "defaultBudget": group.get("default_budget"),
    }
    for operation in operations:
        if not isinstance(operation, dict):
            raise ControlPlaneValidationError("SCIM PatchOp operation must be an object")
        op = str(operation.get("op") or "").strip().lower()
        if op not in {"add", "replace", "remove"}:
            raise ControlPlaneValidationError(f"unsupported SCIM patch op: {op}")
        path = operation.get("path")
        value = operation.get("value")
        if path is None or str(path).strip() == "":
            if not isinstance(value, dict):
                raise ControlPlaneValidationError("pathless SCIM patch requires an object value")
            for key, item in value.items():
                _apply_scim_group_patch_field(data, str(key), item, op)
            continue
        _apply_scim_group_patch_field(data, str(path), value, op)
    return _parse_scim_group_payload(data, require_all=True)


def _apply_scim_group_patch_field(data: dict[str, Any], field: str, value: Any, op: str) -> None:
    import re

    cleaned = field.strip()
    lowered = cleaned.lower()
    if lowered.startswith(SCIM_EXTENSION_GROUP.lower() + ":"):
        lowered = lowered[len(SCIM_EXTENSION_GROUP) + 1 :]
    if lowered in {"displayname"}:
        data["displayName"] = None if op == "remove" else value
        return
    if lowered in {"externalid"}:
        data["externalId"] = None if op == "remove" else value
        return
    if lowered in {"role"}:
        data["role"] = None if op == "remove" else value
        return
    if lowered in {"workspaceid", "workspace_id"}:
        data["workspaceId"] = None if op == "remove" else value
        return
    if lowered in {"defaultbudget", "default_budget"}:
        data["defaultBudget"] = None if op == "remove" else value
        return
    member_match = re.fullmatch(r'members\[(?:value\s+eq\s+)?"([^"]+)"\]', cleaned, re.IGNORECASE)
    if lowered == "members" or member_match:
        if lowered == "members":
            if isinstance(value, list):
                incoming = [item.get("value") if isinstance(item, dict) else item for item in value]
            elif isinstance(value, dict):
                incoming = [value.get("value")]
            else:
                incoming = [value]
            incoming = [str(item) for item in incoming if isinstance(item, str) and item]
        else:
            incoming = [member_match.group(1)] if member_match else []
        current = list(data.get("members") or [])
        if op == "add":
            for item in incoming:
                if item not in current:
                    current.append(item)
        elif op == "remove":
            current = [item for item in current if item not in incoming] if incoming else []
        else:
            current = incoming
        data["members"] = current
        return
    raise ControlPlaneValidationError(f"unsupported SCIM group patch path: {field}")


def get_control_plane_service(settings: Settings | None = None) -> ControlPlaneService:
    return ControlPlaneService(settings or get_settings())
