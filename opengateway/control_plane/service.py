"""Control-plane service: workspaces, users, roles, keys and review flow.

ADR-009 / issues #138 and #139. All mutations run under a process-wide lock,
load the persisted JSON state, validate and optionally gate on a deterministic
review digest, then save atomically and append an audit event.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
import threading
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import yaml  # type: ignore[import-untyped]

from opengateway.config import Settings, get_settings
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
    InvalidApiKeyError,
    KeyDisabledError,
    KeyExpiredError,
    PermissionDeniedError,
    ReviewRequiredError,
    SessionRequiredError,
)
from opengateway.keys import generate_key

_STATE_LOCK = threading.RLock()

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


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:32]


def _fingerprint(secret: str) -> str:
    if len(secret) <= 14:
        return "****"
    return f"{secret[:10]}...{secret[-4:]}"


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
            state = self._load()
            result = mutate(state)
            self.store.save(state)
            return cast(dict[str, Any], result)

    def _now_iso(self) -> str:
        return _iso(_now())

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
    ) -> None:
        entry = {
            "id": _new_id("aud"),
            "timestamp": self._now_iso(),
            "action": action,
            "target_type": target_type,
            "target_id": str(target_id) if target_id is not None else None,
            "actor": actor.to_actor()
            if actor is not None
            else {"kind": "system", "id": "system", "label": "system", "session": False},
            "details": details or {},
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

    def lookup_inference_key(self, key_hash: str) -> dict[str, Any] | None:
        with _STATE_LOCK:
            state = self._load()
            key = None
            for candidate in state.get("keys", {}).values():
                if candidate.get("key_hash") == key_hash:
                    key = candidate
                    break
        if key is None:
            return None
        now = _now()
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

        return self._atomic(_mutate)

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

        return self._atomic(_mutate)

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
        sensitive = (org_role in {"owner", "admin"}) or (workspace_role == "workspace_admin")
        if sensitive:
            self.require_dashboard_session(actor, require_org_admin=True, workspace_id=workspace_id)
        token = f"inv_{secrets.token_urlsafe(24)}"
        now = self._now_iso()
        expires = _optional_timestamp(expires_at) or _iso(_now() + timedelta(days=7))

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            if workspace_id is not None:
                self._require_workspace(state, workspace_id)
            invite = {
                "id": _new_id("inv"),
                "email": email,
                "name": name.strip() if isinstance(name, str) else "",
                "org_role": org_role,
                "workspace_id": workspace_id,
                "workspace_role": workspace_role,
                "token_hash": _hash_secret(token),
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
        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            invite = state["invites"].get(invite_id)
            if invite is None:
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
        token_hash = _hash_secret(token)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            invite = None
            for candidate in state["invites"].values():
                if candidate.get("token_hash") == token_hash:
                    invite = candidate
                    break
            if invite is None:
                raise InvalidApiKeyError("invalid invite token")
            now_dt = _now()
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
            if user is None:
                user = {
                    "id": _new_id("usr"),
                    "email": email,
                    "name": (name or invite.get("name") or "").strip(),
                    "status": "active",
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
    ) -> dict[str, Any]:
        name = _string(name, "name")
        if kind not in KEY_KINDS:
            raise ControlPlaneValidationError(f"kind must be one of {', '.join(KEY_KINDS)}")
        if kind == "workspace" and owner_user_id is not None:
            raise ControlPlaneValidationError("workspace keys cannot have owner_user_id")
        if kind == "personal" and not owner_user_id:
            raise ControlPlaneValidationError("personal keys require owner_user_id")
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
                "key_hash": _hash_secret(secret),
                "fingerprint": _fingerprint(secret),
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

    def rotate_key(
        self,
        actor: AdminPrincipal,
        key_id: str,
        *,
        expires_at: str | None = None,
        lifetime_days: int | None = None,
        acknowledge: str | None = None,
    ) -> dict[str, Any]:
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
            now = self._now_iso()
            key["key_hash"] = _hash_secret(secret)
            key["fingerprint"] = _fingerprint(secret)
            key["expires_at"] = proposed_expiry
            key["rotated_at"] = now
            key["updated_at"] = now
            if status == "expired":
                key["status"] = "active"
            self._audit(
                state,
                actor,
                "key.rotate",
                "api_key",
                key_id,
                details={"expires_at": proposed_expiry},
                review_digest=digest if reducing else None,
            )
            result = _public_key(key, _now())
            result["secret"] = secret
            if reducing:
                result["review_digest"] = digest
            return result

        return self._atomic(_mutate)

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
                "key_hash": _hash_secret(secret),
                "fingerprint": _fingerprint(secret),
                "status": "active",
                "expires_at": expiry,
                "created_at": now,
                "updated_at": now,
                "created_by": actor.id,
                "revoked_at": None,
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

    def get_admin_key_public(self, admin_key_id: str) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            record = state["admin_keys"].get(admin_key_id)
        if record is None:
            raise ControlPlaneNotFoundError("admin key not found")
        return _public_admin_key(record, _now())

    def rotate_admin_key(self, actor: AdminPrincipal, admin_key_id: str) -> dict[str, Any]:
        self.require_dashboard_session(actor, require_org_admin=True)

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = state["admin_keys"].get(admin_key_id)
            if record is None:
                raise ControlPlaneNotFoundError("admin key not found")
            if _admin_key_effective_status(record, _now()) == "revoked":
                raise ControlPlaneValidationError("revoked admin keys cannot be rotated")
            secret = generate_key(prefix="sk-admin-og")
            now = self._now_iso()
            record["key_hash"] = _hash_secret(secret)
            record["fingerprint"] = _fingerprint(secret)
            record["updated_at"] = now
            record["rotated_at"] = now
            self._audit(state, actor, "admin_key.rotate", "admin_key", admin_key_id)
            result = _public_admin_key(record, _now())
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
                self._audit(state, actor, "admin_key.revoke", "admin_key", admin_key_id)
            return _public_admin_key(record, _now())

        return self._atomic(_mutate)

    def authenticate_admin_key(self, key_hash: str) -> AdminPrincipal | None:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            for record in state["admin_keys"].values():
                if record.get("key_hash") != key_hash:
                    continue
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
        return None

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
                "token_hash": _hash_secret(token),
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
    ) -> dict[str, Any]:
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
                "token_hash": _hash_secret(token),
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

    def list_sessions(
        self, *, user_id: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        now = _now()
        with _STATE_LOCK:
            state = self._load()
            items = []
            for session in state["sessions"].values():
                if user_id is not None and session.get("user_id") != user_id:
                    continue
                public = _public_session(session, now)
                items.append(public)
        items.sort(key=lambda item: (str(item.get("created_at")), str(item.get("id"))))
        page, next_cursor = _paginate(items, cursor=cursor, limit=limit)
        return {"sessions": page, "next_cursor": next_cursor}

    def revoke_session(self, actor: AdminPrincipal, session_id: str) -> dict[str, Any]:
        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            session = state["sessions"].get(session_id)
            if session is None:
                raise ControlPlaneNotFoundError("session not found")
            if session.get("revoked_at") is None:
                session["revoked_at"] = self._now_iso()
                self._audit(state, actor, "session.revoke", "session", session_id)
            return _public_session(session, _now())

        return self._atomic(_mutate)

    def authenticate_session(self, token: str) -> AdminPrincipal | None:
        token_hash = _hash_secret(token)
        with _STATE_LOCK:
            state = self._load()
            record = None
            for candidate in state["sessions"].values():
                if candidate.get("token_hash") == token_hash:
                    record = candidate
                    break
            if record is None:
                return None
            now = _now()
            if record.get("revoked_at") is not None:
                return None
            if _parse_timestamp(str(record.get("expires_at"))) <= now:
                return None
            user = state["users"].get(record.get("user_id"))
            if user is None or user.get("status") != "active":
                return None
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

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = {
                "id": _new_id("dev"),
                "device_code_hash": _hash_secret(device_code),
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
                "token_secret": None,
            }
            state["device_codes"][record["id"]] = record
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
            if status == "pending" and _parse_timestamp(str(record["expires_at"])) <= now_dt:
                record["status"] = "expired"
                raise ControlPlaneValidationError("device code has expired")
            if status != "pending":
                raise ControlPlaneValidationError(f"device code is {status}")
            chosen_preset = preset or str(record.get("preset") or "operator")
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
                "key_hash": _hash_secret(secret),
                "fingerprint": _fingerprint(secret),
                "status": "active",
                "expires_at": None,
                "created_at": now,
                "updated_at": now,
                "created_by": actor.id,
                "devices": True,
                "revoked_at": None,
            }
            state["admin_keys"][key_record["id"]] = key_record
            record["status"] = "approved"
            record["preset"] = chosen_preset
            record["scopes"] = sorted(effective_scopes)
            record["approved_at"] = now
            record["approved_by"] = actor.to_actor()
            record["admin_key_id"] = key_record["id"]
            record["token_secret"] = secret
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
        token_hash = _hash_secret(device_code)
        now_dt = _now()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            record = None
            for candidate in state["device_codes"].values():
                if candidate.get("device_code_hash") == token_hash:
                    record = candidate
                    break
            if record is None:
                raise ControlPlaneNotFoundError("unknown device code")
            status = self._device_status(record, now_dt)
            if status == "pending" and _parse_timestamp(str(record["expires_at"])) <= now_dt:
                record["status"] = "expired"
                status = "expired"
            if status == "approved":
                token = record.pop("token_secret", None)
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
            public = _public_device(record, now_dt)
            if status == "pending":
                public["interval"] = float(record.get("interval_seconds") or 2.0)
            return public

        return self._atomic(_mutate)

    def deny_device_code(self, actor: AdminPrincipal, *, user_code: str) -> dict[str, Any]:
        if actor.kind not in {"root", "legacy_admin"} and not actor.session:
            raise SessionRequiredError(
                "a dashboard owner/admin session or root key is required to deny device login"
            )
        code = _string(user_code, "user_code").upper().replace(" ", "")
        if "-" not in code and len(code) == 8:
            code = f"{code[:4]}-{code[4:]}"
        now_dt = _now()

        def _mutate(state: dict[str, Any]) -> dict[str, Any]:
            for candidate in state["device_codes"].values():
                if candidate.get("user_code") == code:
                    if candidate.get("status") == "pending":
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

    @staticmethod
    def _device_status(record: dict[str, Any], now: datetime) -> str:
        status = str(record.get("status") or "pending")
        if status == "pending" and _parse_timestamp(str(record["expires_at"])) <= now:
            return "expired"
        return status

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
            ],
        }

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
    ) -> dict[str, Any]:
        with _STATE_LOCK:
            state = self._load()
            items = []
            for event in state.get("audit", []):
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
    }


def _public_device(record: dict[str, Any], now: datetime) -> dict[str, Any]:
    status = str(record.get("status") or "pending")
    if status == "pending" and _parse_timestamp(str(record["expires_at"])) <= now:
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


def get_control_plane_service(settings: Settings | None = None) -> ControlPlaneService:
    return ControlPlaneService(settings or get_settings())
