"""Management-plane authentication: root, admin keys, sessions and legacy admins.

Inference keys (``sk-og-...``) are never accepted on management routes.
Sensitive changes additionally require a signed-in dashboard session
(``session_required`` for admin keys).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request

from opengateway.control_plane.principal import AdminPrincipal
from opengateway.control_plane.service import ControlPlaneService, get_control_plane_service
from opengateway.errors import (
    InvalidApiKeyError,
    PermissionDeniedError,
    SessionRequiredError,
)
from opengateway.key_hashes import constant_time_equals
from opengateway.mojo_bridge.auth import authenticate_authorization


def _extract_bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return token
    session_header = request.headers.get("x-og-session", "").strip()
    if session_header:
        return session_header
    return None


def _hash_secret(secret: str, settings: Any | None = None) -> str:
    from opengateway.key_hashes import hash_secret

    return hash_secret(secret, settings)


def _audit_auth_failure(
    request: Request,
    *,
    token: str | None,
    reason: str,
    error_code: str = "invalid_api_key",
) -> None:
    """Record a control-plane auth failure without leaking credentials."""
    try:
        from opengateway.audit import record_audit_event
        from opengateway.traces import mask_key

        path = request.url.path if request.url else "/"
        actor = (mask_key(token) if token else None) or "anonymous"
        request_id = getattr(getattr(request, "state", None), "request_id", None)
        record_audit_event(
            actor,
            "auth.failure",
            path or "/",
            outcome="denied",
            details={"error_code": error_code, "reason": reason},
            request_id=str(request_id) if request_id else None,
        )
    except Exception:
        pass


def authenticate_management(request: Request, service: ControlPlaneService) -> AdminPrincipal:
    token = _extract_bearer(request)
    if token is None:
        _audit_auth_failure(request, token=None, reason="missing_token")
        raise InvalidApiKeyError("missing or malformed authorization header")

    root_key = service.settings.root_key
    if constant_time_equals(token, root_key):
        return AdminPrincipal(
            kind="root",
            id="root",
            label="root",
            scopes=frozenset(service.authz_matrix()["scopes"]),
            session=False,
            org_roles=frozenset({"owner"}),
        )

    if token.startswith("sess_"):
        principal = service.authenticate_session(token)
        if principal is None:
            _audit_auth_failure(request, token=token, reason="invalid_session")
            raise InvalidApiKeyError("invalid or expired dashboard session")
        return principal

    admin_principal = service.authenticate_admin_token(token)
    if admin_principal is not None:
        return admin_principal

    # Legacy virtual-key auth: is_admin=True keys remain org admins; an
    # inference key that authenticates but is not an admin gets 403.
    try:
        result = authenticate_authorization(f"Bearer {token}")
    except Exception as exc:
        code = getattr(exc, "code", "invalid_api_key")
        _audit_auth_failure(
            request,
            token=token,
            reason=type(exc).__name__,
            error_code=str(code),
        )
        raise
    if result.is_admin:
        return AdminPrincipal(
            kind="legacy_admin",
            id=result.key_id,
            label=result.name or result.key_id,
            scopes=frozenset(service.authz_matrix()["scopes"]),
            session=False,
            org_roles=frozenset({"owner"}),
        )
    _audit_auth_failure(
        request,
        token=token,
        reason="PermissionDeniedError",
        error_code="permission_denied",
    )
    raise PermissionDeniedError("inference keys are not accepted on management routes")


def get_management_service() -> ControlPlaneService:
    return get_control_plane_service()


def require_scope(scope: str) -> Callable[[Request], AdminPrincipal]:
    def _dependency(request: Request) -> AdminPrincipal:
        service = get_management_service()
        principal = authenticate_management(request, service)
        service.authorize_scope(principal, scope)
        return principal

    return _dependency


def require_admin(request: Request) -> AdminPrincipal:
    service = get_management_service()
    return authenticate_management(request, service)


def require_dashboard(scope: str) -> Callable[[Request], AdminPrincipal]:
    def _dependency(request: Request) -> AdminPrincipal:
        service = get_management_service()
        principal = authenticate_management(request, service)
        service.authorize_scope(principal, scope)
        if not principal.session:
            raise SessionRequiredError("a signed-in dashboard session is required")
        return principal

    return _dependency


def principal_from_virtual_key_like(principal: AdminPrincipal) -> Any:
    return principal
