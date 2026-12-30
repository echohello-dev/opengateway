"""Control-plane HTTP API under ``/admin/v1`` (ADR-009, issues #138/#139)."""

from __future__ import annotations

import hmac
import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from opengateway.control_plane.auth import require_admin, require_dashboard, require_scope
from opengateway.control_plane.errors import (
    ControlPlaneNotFoundError,
    ControlPlaneValidationError,
)
from opengateway.control_plane.principal import AdminPrincipal
from opengateway.control_plane.service import ControlPlaneService, get_control_plane_service
from opengateway.errors import (
    GatewayError,
    InvalidJsonError,
    InvalidRequestError,
    PermissionDeniedError,
)

router = APIRouter(prefix="/admin/v1", tags=["control-plane"])


def _service() -> ControlPlaneService:
    return get_control_plane_service()


def _map_error(exc: Exception) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, ControlPlaneNotFoundError):
        return GatewayError(str(exc), code="not_found")
    if isinstance(exc, ControlPlaneValidationError):
        return InvalidRequestError(str(exc))
    raise exc


async def _read_object(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    from opengateway.request_validation import (
        json_content_types,
        parse_json_bytes,
        read_body_limited,
    )

    raw = await read_body_limited(request, allowed_content_types=json_content_types())
    if not raw:
        if allow_empty:
            return {}
        raise InvalidJsonError("empty request body")
    from typing import cast

    return cast(dict[str, Any], parse_json_bytes(raw))


def _authorize_workspace(
    service: ControlPlaneService,
    principal: AdminPrincipal,
    workspace_id: str,
    scope: str,
) -> None:
    service.authorize_workspace(principal, workspace_id, scope)


def _handle(exc: Exception) -> GatewayError:
    return _map_error(exc)


# ── Sessions ────────────────────────────────────────────────────────────────


@router.post("/sessions")
async def create_session(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> JSONResponse:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        result = service.create_session(
            principal,
            user_id=body.get("user_id"),
            email=body.get("email"),
            name=body.get("name"),
            role=body.get("role", "owner"),
            ttl_hours=body.get("ttl_hours", 12),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content=result)


@router.get("/me")
async def get_me(principal: AdminPrincipal = Depends(require_admin)) -> dict[str, Any]:
    """Session context: principal, roles, scopes and accessible workspaces."""
    return _service().principal_context(principal)


@router.get("/models")
async def list_admin_models(
    workspace_id: str | None = None,
    include_unavailable: bool = True,
    principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    """Catalogue rows with availability for the dashboard and CLI."""
    service = _service()
    try:
        if workspace_id is not None:
            service.authorize_workspace(principal, workspace_id, "providers:read")
            service.get_workspace(workspace_id)
        from opengateway.model_discovery import list_model_rows

        rows = list_model_rows(
            key_models=None,
            include_unavailable=include_unavailable,
            workspace_id=workspace_id,
        )
        return {"models": rows, "count": len(rows)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/sessions")
async def list_sessions(
    user_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("sessions:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        if (
            principal.session
            and principal.user_id
            and not (principal.org_roles & {"owner", "admin"})
        ):
            user_id = principal.user_id
        return service.list_sessions(
            user_id=user_id,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=service.accessible_workspace_ids(principal),
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.delete("/sessions/{session_id}")
async def revoke_session(
    session_id: str,
    principal: AdminPrincipal = Depends(require_scope("sessions:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"session": service.revoke_session(principal, session_id)}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Users and invites ───────────────────────────────────────────────────────


@router.post("/users")
async def create_user(
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> JSONResponse:
    body = await _read_object(request)
    service = _service()
    try:
        if service.accessible_workspace_ids(principal) is not None:
            raise PermissionDeniedError("organisation admin role required to create users")
        user = service.create_user(
            principal, email=body.get("email", ""), name=body.get("name", "")
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"user": user})


@router.get("/users")
async def list_users(
    email: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        allowed = service.accessible_workspace_ids(principal)
        return service.list_users(
            email=email,
            status=status,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=allowed,
            self_user_id=principal.user_id if allowed is not None else None,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/users/{user_id}")
async def get_user(
    user_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        user = service.get_user(user_id)
        allowed = service.accessible_workspace_ids(principal)
        if allowed is not None and user_id != principal.user_id:
            roles = service.list_role_assignments(
                user_id=user_id, allowed_workspace_ids=allowed, limit=200
            )["role_assignments"]
            if not roles:
                raise PermissionDeniedError("user is outside this principal's workspace scope")
        return {"user": user}
    except Exception as exc:
        raise _handle(exc) from exc


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    body = await _read_object(request)
    unknown = set(body) - {"name", "status"}
    if unknown:
        raise InvalidRequestError(f"unknown user fields: {', '.join(sorted(unknown))}")
    service = _service()
    try:
        if service.accessible_workspace_ids(principal) is not None:
            raise PermissionDeniedError("organisation admin role required to update users")
        user = service.update_user(
            principal, user_id, name=body.get("name"), status=body.get("status")
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return {"user": user}


@router.post("/invites")
async def create_invite(
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> JSONResponse:
    body = await _read_object(request)
    service = _service()
    workspace_id = body.get("workspace_id")
    try:
        allowed = service.accessible_workspace_ids(principal)
        if workspace_id is not None:
            service.authorize_workspace(principal, str(workspace_id), "roles:write")
        elif allowed is not None:
            raise PermissionDeniedError("organisation admin role required for organisation invites")
        invite = service.create_invite(
            principal,
            email=body.get("email", ""),
            name=body.get("name", ""),
            org_role=body.get("org_role"),
            workspace_id=body.get("workspace_id"),
            workspace_role=body.get("workspace_role"),
            expires_at=body.get("expires_at"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"invite": invite})


@router.get("/invites")
async def list_invites(
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        return service.list_invites(
            status=status,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=service.accessible_workspace_ids(principal),
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.delete("/invites/{invite_id}")
async def revoke_invite(
    invite_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"invite": service.revoke_invite(principal, invite_id)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/invites/accept")
async def accept_invite(request: Request) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    try:
        return service.accept_invite(token=body.get("token", ""), name=body.get("name"))
    except Exception as exc:
        raise _handle(exc) from exc


# ── Role assignments ────────────────────────────────────────────────────────


@router.post("/users/{user_id}/roles")
async def assign_user_role(
    user_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> JSONResponse:
    body = await _read_object(request)
    workspace_id = body.get("workspace_id")
    service = _service()
    try:
        if workspace_id is not None:
            service.authorize_workspace(principal, workspace_id, "roles:write")
        elif service.accessible_workspace_ids(principal) is not None:
            raise PermissionDeniedError(
                "organisation admin role required to grant organisation roles"
            )
        assignment = service.assign_role(
            principal,
            user_id,
            role=body.get("role", ""),
            workspace_id=workspace_id,
            expires_at=body.get("expires_at"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"role_assignment": assignment})


@router.get("/users/{user_id}/roles")
async def list_user_roles(
    user_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        allowed = service.accessible_workspace_ids(principal)
        return service.list_user_roles(
            user_id,
            allowed_workspace_ids=allowed,
            self_user_id=principal.user_id if allowed is not None else None,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/role-assignments")
async def list_role_assignments(
    user_id: str | None = None,
    workspace_id: str | None = None,
    role: str | None = None,
    scope: str | None = None,
    active: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        allowed = service.accessible_workspace_ids(principal)
        if workspace_id is not None:
            service.authorize_workspace(principal, workspace_id, "roles:read")
        return service.list_role_assignments(
            user_id=user_id,
            workspace_id=workspace_id,
            role=role,
            scope=scope,
            active=active,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=allowed,
            self_user_id=principal.user_id if allowed is not None else None,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.delete("/role-assignments/{assignment_id}")
async def revoke_role_assignment(
    assignment_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"role_assignment": service.revoke_role(principal, assignment_id)}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Workspaces ──────────────────────────────────────────────────────────────


@router.post("/workspaces")
async def create_workspace(
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> JSONResponse:
    body = await _read_object(request)
    service = _service()
    try:
        workspace = service.create_workspace(
            principal,
            slug=body.get("slug", ""),
            name=body.get("name", ""),
            purpose=body.get("purpose", "project"),
            policy=body.get("policy"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"workspace": workspace})


@router.get("/workspaces")
async def list_workspaces(
    status: str | None = None,
    purpose: str | None = None,
    slug: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("workspaces:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        return service.list_workspaces(
            status=status,
            purpose=purpose,
            slug=slug,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=service.accessible_workspace_ids(principal),
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/workspaces/{workspace_id}")
async def get_workspace(
    workspace_id: str,
    principal: AdminPrincipal = Depends(require_scope("workspaces:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:read")
        return {"workspace": service.get_workspace(workspace_id)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.patch("/workspaces/{workspace_id}")
async def rename_workspace(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> dict[str, Any]:
    body = await _read_object(request)
    unknown = set(body) - {"name"}
    if unknown:
        raise InvalidRequestError(f"unknown workspace fields: {', '.join(sorted(unknown))}")
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:write")
        workspace = service.rename_workspace(principal, workspace_id, name=body.get("name", ""))
    except Exception as exc:
        raise _handle(exc) from exc
    return {"workspace": workspace}


@router.post("/workspaces/{workspace_id}/pause")
async def pause_workspace(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> dict[str, Any]:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:write")
        workspace = service.pause_workspace(
            principal, workspace_id, acknowledge=body.get("acknowledge")
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return {"workspace": workspace}


@router.post("/workspaces/{workspace_id}/resume")
async def resume_workspace(
    workspace_id: str,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:write")
        return {"workspace": service.resume_workspace(principal, workspace_id)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/workspaces/{workspace_id}/archive")
async def archive_workspace(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> dict[str, Any]:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:write")
        workspace = service.archive_workspace(
            principal, workspace_id, acknowledge=body.get("acknowledge")
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return {"workspace": workspace}


@router.post("/workspaces/{workspace_id}/restore")
async def restore_workspace(
    workspace_id: str,
    principal: AdminPrincipal = Depends(require_scope("workspaces:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "workspaces:write")
        return {"workspace": service.restore_workspace(principal, workspace_id)}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Workspace policy ────────────────────────────────────────────────────────


@router.get("/workspaces/{workspace_id}/policy")
async def get_workspace_policy(
    workspace_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "policies:read")
        return service.get_policy(workspace_id)
    except Exception as exc:
        raise _handle(exc) from exc


@router.put("/workspaces/{workspace_id}/policy")
async def update_workspace_policy(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    acknowledge = body.pop("acknowledge", None)
    remediation = body.pop("remediation", None)
    try:
        _authorize_workspace(service, principal, workspace_id, "policies:write")
        return service.update_policy(
            principal,
            workspace_id,
            body,
            acknowledge=acknowledge,
            remediation=remediation,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/workspaces/{workspace_id}/policy/export")
async def export_workspace_policy(
    workspace_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> Response:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "policies:read")
        content = service.export_policy_yaml(workspace_id)
    except Exception as exc:
        raise _handle(exc) from exc
    return PlainTextResponse(content, media_type="application/yaml")


@router.post("/workspaces/{workspace_id}/policy/apply")
async def apply_workspace_policy_file(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_dashboard("policies:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "policies:write")
    except Exception as exc:
        raise _handle(exc) from exc
    from opengateway.request_validation import json_content_types, read_body_limited

    raw = await read_body_limited(
        request,
        allowed_content_types=(
            *json_content_types(),
            "application/yaml",
            "text/yaml",
            "text/plain",
        ),
    )
    if not raw:
        raise InvalidJsonError("empty request body")
    content_type = request.headers.get("content-type", "")
    acknowledge: str | None = None
    remediation: dict[str, Any] | None = None
    if "json" in content_type or raw.lstrip().startswith(b"{"):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidJsonError("request body must be JSON or YAML") from exc
        if not isinstance(payload, dict):
            raise InvalidJsonError("request body must be a JSON object")
        if "content" in payload:
            content = payload.get("content")
            if not isinstance(content, str):
                raise InvalidRequestError("content must be a YAML string")
            acknowledge = payload.get("acknowledge")
            remediation = payload.get("remediation")
        else:
            # A JSON policy document without a wrapper is accepted too.
            import yaml  # type: ignore[import-untyped]

            content = yaml.safe_dump(payload, sort_keys=True)
    else:
        content = raw.decode("utf-8")
    try:
        return service.apply_policy_yaml(
            principal,
            workspace_id,
            content,
            acknowledge=acknowledge,
            remediation=remediation,
        )
    except Exception as exc:
        raise _handle(exc) from exc


# ── API keys ────────────────────────────────────────────────────────────────


@router.post("/workspaces/{workspace_id}/keys")
async def create_key(
    workspace_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> JSONResponse:
    body = await _read_object(request)
    service = _service()
    try:
        _authorize_workspace(service, principal, workspace_id, "keys:write")
        key = service.create_key(
            principal,
            workspace_id,
            name=body.get("name", ""),
            kind=body.get("kind", "workspace"),
            owner_user_id=body.get("owner_user_id"),
            models=body.get("models"),
            expires_at=body.get("expires_at"),
            lifetime_days=body.get("lifetime_days"),
            max_budget=body.get("max_budget"),
            max_cost_usd=body.get("max_cost_usd"),
            rpm_limit=body.get("rpm_limit"),
            tpm_limit=body.get("tpm_limit"),
            auto_rotate=body.get("auto_rotate", False),
            rotation_interval_days=body.get("rotation_interval_days"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"key": key})


@router.get("/keys")
async def list_keys(
    workspace_id: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    owner_user_id: str | None = None,
    name: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("keys:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        allowed = service.accessible_workspace_ids(principal)
        if workspace_id is not None:
            service.authorize_workspace(principal, workspace_id, "keys:read")
        return service.list_keys(
            workspace_id=workspace_id,
            status=status,
            kind=kind,
            owner_user_id=owner_user_id,
            name=name,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=allowed,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/keys/{key_id}")
async def get_key(
    key_id: str,
    principal: AdminPrincipal = Depends(require_scope("keys:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:read")
        return {"key": key}
    except Exception as exc:
        raise _handle(exc) from exc


@router.patch("/keys/{key_id}")
async def update_key(
    key_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    acknowledge = body.pop("acknowledge", None)
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:write")
        updated = service.update_key(principal, key_id, body, acknowledge=acknowledge)
    except Exception as exc:
        raise _handle(exc) from exc
    return {"key": updated}


@router.post("/keys/{key_id}/rotate")
async def rotate_key(
    key_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:write")
        rotated = service.rotate_key(
            principal,
            key_id,
            expires_at=body.get("expires_at"),
            lifetime_days=body.get("lifetime_days"),
            grace_seconds=body.get(
                "grace_seconds", body.get("grace_period_seconds", body.get("overlap_seconds"))
            ),
            acknowledge=body.get("acknowledge"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return {"key": rotated}


@router.post("/keys/rotate-due")
async def rotate_due_keys(
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return service.rotate_due_keys(principal)
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/keys/cleanup-grace")
async def cleanup_grace_hashes(
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return service.cleanup_expired_grace_hashes(principal)
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/keys/{key_id}/enable")
async def enable_key(
    key_id: str,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:write")
        return {"key": service.key_transition(principal, key_id, "enable")}
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/keys/{key_id}/disable")
async def disable_key(
    key_id: str,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:write")
        return {"key": service.key_transition(principal, key_id, "disable")}
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/keys/{key_id}/revoke")
async def revoke_key(
    key_id: str,
    principal: AdminPrincipal = Depends(require_scope("keys:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        key = service.get_key(key_id)
        _authorize_workspace(service, principal, str(key["workspace_id"]), "keys:write")
        return {"key": service.key_transition(principal, key_id, "revoke")}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Admin keys ──────────────────────────────────────────────────────────────


@router.post("/admin-keys")
async def create_admin_key(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> JSONResponse:
    service = _service()
    try:
        service.authorize_scope(principal, "admin_keys:write")
        body = await _read_object(request)
        key = service.create_admin_key(
            principal,
            name=body.get("name", ""),
            preset=body.get("preset", ""),
            scopes=body.get("scopes"),
            workspace_id=body.get("workspace_id"),
            expires_at=body.get("expires_at"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"admin_key": key})


@router.get("/admin-keys")
async def list_admin_keys(
    preset: str | None = None,
    status: str | None = None,
    workspace_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("admin_keys:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        allowed = service.accessible_workspace_ids(principal)
        return service.list_admin_keys(
            preset=preset,
            status=status,
            workspace_id=workspace_id,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=allowed,
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/admin-keys/{admin_key_id}")
async def get_admin_key(
    admin_key_id: str,
    principal: AdminPrincipal = Depends(require_scope("admin_keys:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {
            "admin_key": service.get_admin_key_public(
                admin_key_id,
                allowed_workspace_ids=service.accessible_workspace_ids(principal),
            )
        }
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/admin-keys/{admin_key_id}/rotate")
async def rotate_admin_key(
    admin_key_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        service.authorize_scope(principal, "admin_keys:write")
        return {
            "admin_key": service.rotate_admin_key(
                principal,
                admin_key_id,
                grace_seconds=body.get(
                    "grace_seconds", body.get("grace_period_seconds", body.get("overlap_seconds"))
                ),
            )
        }
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/admin-keys/{admin_key_id}/revoke")
async def revoke_admin_key(
    admin_key_id: str,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    service = _service()
    try:
        service.authorize_scope(principal, "admin_keys:write")
        return {"admin_key": service.revoke_admin_key(principal, admin_key_id)}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Device login (ADR-011 / issue #144) ──────────────────────────────────────


def _base_url(request: Request) -> str:
    settings = _service().settings
    if settings.public_url:
        return settings.public_url.rstrip("/")
    try:
        return str(request.base_url).rstrip("/")
    except Exception:
        return ""


def _client_source(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/device/codes")
async def create_device_code(request: Request) -> JSONResponse:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        result = service.create_device_code(
            client_name=str(body.get("client_name") or "og CLI"),
            preset=str(body.get("preset") or "operator"),
            source=_client_source(request),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    base = _base_url(request)
    verify = f"{base}/admin/v1/device/verify"
    result["verification_uri"] = verify
    result["verification_uri_complete"] = f"{verify}?user_code={result['user_code']}"
    return JSONResponse(status_code=201, content=result)


@router.get("/device/verify", response_class=HTMLResponse)
async def device_verify_page(request: Request, user_code: str = "") -> HTMLResponse:
    import html

    service = _service()
    try:
        details = service.get_device_request(user_code) or {}
    except Exception:
        details = {}
    code = html.escape(user_code)
    client_name = html.escape(str(details.get("client_name") or "unknown client"))
    requested_preset = html.escape(str(details.get("preset") or "operator"))
    status = html.escape(str(details.get("status") or "unknown"))
    warning = ""
    use_requested_option = '<option value="">Use requested preset</option>'
    if details.get("preset") == "admin":
        warning = (
            "<p><strong>Warning:</strong> this request asks for the <code>admin</code> "
            "preset. Select the preset explicitly to approve it.</p>"
        )
        use_requested_option = ""
    nonce = secrets.token_urlsafe(16)
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenGateway device login</title>
<style nonce="{nonce}">body{{font-family:system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem}}
input,select,button{{display:block;width:100%;padding:.6rem;margin:.5rem 0;font:inherit}}
button{{cursor:pointer}}pre{{background:#f4f4f4;padding:1rem;overflow:auto}}
.warning{{background:#fff4e5;padding:.75rem;border:1px solid #f0b429}}</style>
</head><body>
<h1>Approve OpenGateway CLI login</h1>
<p>Request details: client <code>{client_name}</code>, requested preset
<code>{requested_preset}</code>, status <code>{status}</code>.</p>
{warning}
<p>Enter the code shown by <code>og auth login</code>. You approve with your own
master key or dashboard session; the CLI never reads it.</p>
<form id="approve-form">
<label>Device code<input id="user_code" name="user_code" value="{code}" autocomplete="off" required></label>
<label>Admin credential (root key or <code>sess_...</code> session)
<input id="credential" name="credential" type="password" autocomplete="off" required></label>
<label>Token preset
<select id="preset" name="preset">
{use_requested_option}
<option value="operator">operator</option>
<option value="admin">admin</option>
<option value="viewer">viewer</option>
<option value="finance">finance</option>
<option value="credential-admin">credential-admin</option>
<option value="workspace-admin">workspace-admin</option>
</select></label>
<button type="submit">Approve</button>
</form>
<pre id="result" hidden></pre>
<script nonce="{nonce}">
document.getElementById('approve-form').addEventListener('submit', async (event) => {{
  event.preventDefault();
  const code = document.getElementById('user_code').value;
  const credential = document.getElementById('credential').value;
  const preset = document.getElementById('preset').value;
  const body = {{user_code: code}};
  if (preset) body.preset = preset;
  const response = await fetch('/admin/v1/device/approve', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json', 'Authorization': 'Bearer ' + credential}},
    body: JSON.stringify(body)
  }});
  const text = await response.text();
  const out = document.getElementById('result');
  out.hidden = false;
  try {{ out.textContent = JSON.stringify(JSON.parse(text), null, 2); }}
  catch (_) {{ out.textContent = text; }}
}});
</script></body></html>"""
    headers = {
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    return HTMLResponse(content=page, headers=headers)


@router.post("/device/approve")
async def approve_device_code(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    try:
        return service.approve_device_code(
            principal,
            user_code=str(body.get("user_code") or ""),
            preset=body.get("preset"),
            scopes=body.get("scopes"),
            name=body.get("name"),
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/device/deny")
async def deny_device_code(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    try:
        return service.deny_device_code(
            principal,
            user_code=str(body.get("user_code") or ""),
        )
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/device/token")
async def poll_device_token(request: Request) -> dict[str, Any]:
    body = await _read_object(request)
    service = _service()
    try:
        return service.poll_device_code(str(body.get("device_code") or ""))
    except Exception as exc:
        raise _handle(exc) from exc


# ── Models (admin read view for CLI) ────────────────────────────────────────


@router.get("/models/{model_id:path}")
async def get_admin_model(
    model_id: str,
    _principal: AdminPrincipal = Depends(require_scope("providers:read")),
) -> dict[str, Any]:
    from opengateway.model_discovery import get_model_row

    try:
        row = get_model_row(model_id, key_models=None)
    except Exception as exc:
        raise _handle(exc) from exc
    return {"model": row}


# ── OIDC SSO ────────────────────────────────────────────────────────────────


@router.get("/sso/config")
async def get_sso_public_config() -> dict[str, Any]:
    """Public SSO provider metadata for the dashboard sign-in button."""
    return _service().sso_public_config()


SSO_STATE_COOKIE = "og_sso_state"


def _request_is_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https"


def _set_sso_state_cookie(response: Response, request: Request, state: str) -> None:
    service = _service()
    response.set_cookie(
        key=SSO_STATE_COOKIE,
        value=state,
        max_age=max(1, int(service.settings.sso_state_ttl_seconds)),
        httponly=True,
        secure=_request_is_secure(request),
        samesite="lax",
        path="/admin/v1/sso",
    )


def _clear_sso_state_cookie(response: Response) -> None:
    response.delete_cookie(
        key=SSO_STATE_COOKIE,
        path="/admin/v1/sso",
        httponly=True,
        samesite="lax",
    )


@router.get("/sso/settings")
async def get_sso_settings(
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        service.require_org_scope(principal)
    except Exception as exc:
        raise _handle(exc) from exc
    return {"settings": service.sso_settings()}


@router.put("/sso/settings")
async def update_sso_settings(
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    body = await _read_object(request)
    acknowledge = body.pop("acknowledge", None)
    service = _service()
    try:
        return service.update_sso_settings(principal, body, acknowledge=acknowledge)
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/sso/login")
async def begin_sso_login(
    request: Request,
    redirect_uri: str | None = None,
    format: str | None = None,
) -> Response:
    service = _service()
    try:
        result = service.begin_sso_login(redirect_uri=redirect_uri)
    except Exception as exc:
        raise _handle(exc) from exc
    if format == "json" or "application/json" in request.headers.get("accept", ""):
        response: Response = JSONResponse(content=result)
    else:
        response = RedirectResponse(url=result["authorization_url"], status_code=302)
    _set_sso_state_cookie(response, request, str(result["state"]))
    return response


@router.get("/sso/callback")
async def complete_sso_login(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> Response:
    if error:
        detail = error_description or error
        raise InvalidRequestError(f"OIDC provider returned an error: {detail}")
    if not code or not state:
        raise InvalidRequestError("code and state query parameters are required")
    cookie_state = request.cookies.get(SSO_STATE_COOKIE)
    if not cookie_state or not hmac.compare_digest(cookie_state, state):
        raise InvalidRequestError("invalid or missing SSO state cookie")
    service = _service()
    try:
        result = service.complete_sso_login(code=code, state=state)
    except Exception as exc:
        raise _handle(exc) from exc
    redirect = result.get("redirect")
    if isinstance(redirect, str) and redirect:
        token = result.get("session_token")
        response: Response = RedirectResponse(
            url=f"{redirect}#session_token={token}", status_code=302
        )
    else:
        response = JSONResponse(content=result)
    _clear_sso_state_cookie(response)
    return response


@router.get("/sso/identities")
async def list_sso_identities(
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        service.require_org_scope(principal)
    except Exception as exc:
        raise _handle(exc) from exc
    return service.list_sso_identities()


@router.delete("/sso/identities/{identity_id}")
async def unlink_sso_identity(
    identity_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"identity": service.unlink_sso_identity(principal, identity_id)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/sso/recovery")
async def create_sso_recovery_session(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> JSONResponse:
    body = await _read_object(request)
    service = _service()
    try:
        result = service.create_recovery_session(
            principal,
            reason=str(body.get("reason") or ""),
            confirm=str(body.get("confirm") or ""),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content=result)


# ── SCIM tokens and disable holds ───────────────────────────────────────────


@router.post("/scim-tokens")
async def create_scim_token(
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> JSONResponse:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        token = service.create_scim_token(
            principal,
            name=body.get("name", "scim"),
            expires_at=body.get("expires_at"),
        )
    except Exception as exc:
        raise _handle(exc) from exc
    return JSONResponse(status_code=201, content={"scim_token": token})


@router.get("/scim-tokens")
async def list_scim_tokens(
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        service.require_org_scope(principal)
        return service.list_scim_tokens(status=status, cursor=cursor, limit=limit)
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/scim-tokens/{token_id}/rotate")
async def rotate_scim_token(
    token_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    body = await _read_object(request, allow_empty=True)
    service = _service()
    try:
        return {
            "scim_token": service.rotate_scim_token(
                principal,
                token_id,
                grace_seconds=body.get(
                    "grace_seconds", body.get("grace_period_seconds", body.get("overlap_seconds"))
                ),
            )
        }
    except Exception as exc:
        raise _handle(exc) from exc


@router.post("/scim-tokens/{token_id}/revoke")
async def revoke_scim_token(
    token_id: str,
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"scim_token": service.revoke_scim_token(principal, token_id)}
    except Exception as exc:
        raise _handle(exc) from exc


@router.get("/disable-holds")
async def list_disable_holds(
    active: bool | None = None,
    principal: AdminPrincipal = Depends(require_scope("roles:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        service.require_org_scope(principal)
    except Exception as exc:
        raise _handle(exc) from exc
    return service.list_disable_holds(active=active)


@router.post("/users/{user_id}/disable-hold/release")
async def release_disable_hold(
    user_id: str,
    principal: AdminPrincipal = Depends(require_scope("roles:write")),
) -> dict[str, Any]:
    service = _service()
    try:
        return {"user": service.release_user_disable_hold(principal, user_id)}
    except Exception as exc:
        raise _handle(exc) from exc


# ── Authz documentation and audit ───────────────────────────────────────────


@router.get("/authz")
async def get_authz_matrix() -> dict[str, Any]:
    """Public least-privilege matrix (no secrets or state)."""
    return _service().authz_matrix()


@router.get("/audit-events")
async def list_audit_events(
    action: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    actor_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_scope("audit:read")),
) -> dict[str, Any]:
    service = _service()
    try:
        return service.list_audit_events(
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor_id=actor_id,
            cursor=cursor,
            limit=limit,
            allowed_workspace_ids=service.accessible_workspace_ids(principal),
        )
    except Exception as exc:
        raise _handle(exc) from exc
