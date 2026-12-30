"""Authenticated control-plane principal and audit-actor helpers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AdminPrincipal:
    kind: str  # root | admin_key | session | legacy_admin
    id: str
    label: str
    scopes: frozenset[str]
    session: bool = False
    workspace_id: str | None = None
    user_id: str | None = None
    org_roles: frozenset[str] = frozenset()
    preset: str | None = None

    def to_actor(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "id": self.id,
            "label": self.label,
            "session": self.session,
        }
