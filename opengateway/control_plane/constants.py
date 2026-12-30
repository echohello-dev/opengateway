"""Control-plane roles, scopes and admin-key presets (ADR-009, issue #138)."""

from __future__ import annotations

from typing import Final

ORG_ROLES: Final = ("owner", "admin", "viewer", "member")
WORKSPACE_ROLES: Final = ("workspace_admin", "workspace_developer", "workspace_viewer")
WORKSPACE_ROLE_ALIASES: Final = {
    "admin": "workspace_admin",
    "developer": "workspace_developer",
    "viewer": "workspace_viewer",
}
WORKSPACE_PURPOSES: Final = ("project", "team", "app", "environment", "sandbox")
KEY_KINDS: Final = ("workspace", "personal")
KEY_STATUSES: Final = ("active", "disabled", "revoked", "expired")

SCOPES: Final = (
    "workspaces:read",
    "workspaces:write",
    "keys:read",
    "keys:write",
    "policies:read",
    "policies:write",
    "roles:read",
    "roles:write",
    "credentials:read",
    "credentials:write",
    "providers:read",
    "providers:write",
    "usage:read",
    "audit:read",
    "observability:read",
    "observability:write",
    "admin_keys:read",
    "admin_keys:write",
    "sessions:read",
    "sessions:write",
)
ALL_SCOPES: Final = frozenset(SCOPES)

READ_SCOPES: Final = frozenset(scope for scope in SCOPES if scope.endswith(":read"))

# Least-privilege admin-key presets. Keep this table in sync with
# docs/control-plane.md; tests assert the documented matrix.
ADMIN_KEY_PRESETS: Final[dict[str, frozenset[str]]] = {
    "admin": ALL_SCOPES,
    "operator": frozenset(
        {
            "workspaces:read",
            "workspaces:write",
            "keys:read",
            "keys:write",
            "policies:read",
            "policies:write",
            "roles:read",
            "providers:read",
            "providers:write",
            "usage:read",
            "observability:read",
            "observability:write",
            "audit:read",
        }
    ),
    "viewer": frozenset(
        {
            "workspaces:read",
            "keys:read",
            "policies:read",
            "roles:read",
            "providers:read",
            "usage:read",
            "observability:read",
            "audit:read",
        }
    ),
    "finance": frozenset(
        {
            "workspaces:read",
            "keys:read",
            "policies:read",
            "usage:read",
            "audit:read",
            "observability:read",
        }
    ),
    "credential-admin": frozenset(
        {
            "workspaces:read",
            "providers:read",
            "credentials:read",
            "credentials:write",
        }
    ),
    "workspace-admin": frozenset(
        {
            "workspaces:read",
            "workspaces:write",
            "keys:read",
            "keys:write",
            "policies:read",
            "policies:write",
            "roles:read",
            "roles:write",
            "providers:read",
            "usage:read",
        }
    ),
}

# Scopes a dashboard session receives for each active organisation role.
ORG_ROLE_SCOPES: Final[dict[str, frozenset[str]]] = {
    "owner": ALL_SCOPES,
    "admin": ALL_SCOPES,
    "viewer": READ_SCOPES,
    "member": frozenset(
        {
            "workspaces:read",
            "keys:read",
            "policies:read",
            "roles:read",
            "providers:read",
            "usage:read",
        }
    ),
}

# Scopes a workspace role contributes inside that workspace only.
WORKSPACE_ROLE_SCOPES: Final[dict[str, frozenset[str]]] = {
    "workspace_admin": frozenset(
        {
            "workspaces:read",
            "workspaces:write",
            "keys:read",
            "keys:write",
            "policies:read",
            "policies:write",
            "roles:read",
            "roles:write",
            "providers:read",
            "usage:read",
            "observability:read",
        }
    ),
    "workspace_developer": frozenset(
        {
            "workspaces:read",
            "keys:read",
            "keys:write",
            "policies:read",
            "providers:read",
            "usage:read",
            "observability:read",
        }
    ),
    "workspace_viewer": frozenset(
        {
            "workspaces:read",
            "keys:read",
            "policies:read",
            "providers:read",
            "usage:read",
            "observability:read",
        }
    ),
}

REMEDIATION_CLAMP_DAYS: Final = (1, 7, 30)
