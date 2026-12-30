"""SCIM 2.0 provisioning API under /scim/v2 (ADR-009 / issue #140).

SCIM routes authenticate only with SCIM tokens created through
``/admin/v1/scim-tokens``. Dashboard sessions, admin keys, root keys and
inference keys are never accepted here.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse

from opengateway.control_plane.errors import (
    ControlPlaneNotFoundError,
    ControlPlaneValidationError,
)
from opengateway.control_plane.service import (
    SCIM_LIST_SCHEMA,
    ControlPlaneService,
    get_control_plane_service,
)
from opengateway.errors import (
    EmailTakenError,
    GatewayError,
    InvalidJsonError,
    ManagedByScimError,
)

router = APIRouter(prefix="/scim/v2", tags=["scim"])

SCIM_ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


class _ScimAuthError(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _service() -> ControlPlaneService:
    return get_control_plane_service()


def _scim_error(
    status: int,
    code: str,
    detail: str,
    *,
    scim_type: str | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "schemas": [SCIM_ERROR_SCHEMA],
        "detail": detail,
        "status": str(status),
        "code": code,
        "error": {"code": code, "message": detail},
    }
    if scim_type:
        body["scimType"] = scim_type
    return JSONResponse(
        status_code=status,
        content=body,
        headers={"x-og-error-code": code},
    )


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, _ScimAuthError):
        return _scim_error(401, "invalid_api_key", exc.detail)
    if isinstance(exc, ControlPlaneNotFoundError):
        return _scim_error(404, "not_found", str(exc))
    if isinstance(exc, ControlPlaneValidationError):
        return _scim_error(400, "invalid_request", str(exc), scim_type="invalidValue")
    if isinstance(exc, EmailTakenError):
        return _scim_error(409, "email_taken", str(exc), scim_type="uniqueness")
    if isinstance(exc, ManagedByScimError):
        return _scim_error(409, "managed_by_scim", str(exc), scim_type="mutability")
    if isinstance(exc, GatewayError):
        return _scim_error(
            exc.status,
            exc.code,
            exc.message,
            scim_type="invalidValue" if exc.status < 500 else None,
        )
    return _scim_error(500, "internal_error", "internal error")


def _authenticate_scim(request: Request) -> dict[str, Any]:
    service = _service()
    if not service.settings.scim_enabled:
        raise _ScimAuthError("SCIM provisioning is disabled")
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token:
        raise _ScimAuthError("missing SCIM bearer token")
    record = service.authenticate_scim_token(token)
    if record is None:
        raise _ScimAuthError("invalid, revoked or expired SCIM token")
    return record


async def _read_scim_object(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        raise InvalidJsonError("empty request body")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidJsonError("request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise InvalidJsonError("request body must be a JSON object")
    return payload


# ── Discovery resources ─────────────────────────────────────────────────────


@router.get("/ServiceProviderConfig")
async def service_provider_config(request: Request) -> Response:
    try:
        _authenticate_scim(request)
    except Exception as exc:
        return _error_response(exc)
    return JSONResponse(
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": 500},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "SCIM bearer token",
                    "description": "SCIM token created through /admin/v1/scim-tokens",
                    "primary": True,
                }
            ],
            "meta": {
                "resourceType": "ServiceProviderConfig",
                "location": "/scim/v2/ServiceProviderConfig",
            },
        }
    )


@router.get("/Schemas")
async def schemas(request: Request) -> Response:
    try:
        _authenticate_scim(request)
    except Exception as exc:
        return _error_response(exc)
    from opengateway.control_plane.service import (
        SCIM_EXTENSION_GROUP,
        SCIM_EXTENSION_USER,
        SCIM_GROUP_SCHEMA,
        SCIM_USER_SCHEMA,
    )

    resources = []
    for schema_id in (
        SCIM_USER_SCHEMA,
        SCIM_GROUP_SCHEMA,
        SCIM_EXTENSION_USER,
        SCIM_EXTENSION_GROUP,
    ):
        resources.append(
            {
                "id": schema_id,
                "name": schema_id.rsplit(":", 1)[-1],
                "attributes": [],
                "meta": {"resourceType": "Schema", "location": f"/scim/v2/Schemas/{schema_id}"},
            }
        )
    return JSONResponse(
        {
            "schemas": [SCIM_LIST_SCHEMA],
            "totalResults": len(resources),
            "startIndex": 1,
            "itemsPerPage": len(resources),
            "Resources": resources,
        }
    )


@router.get("/ResourceTypes")
async def resource_types(request: Request) -> Response:
    try:
        _authenticate_scim(request)
    except Exception as exc:
        return _error_response(exc)
    resources = [
        {
            "id": "User",
            "name": "User",
            "endpoint": "/Users",
            "schema": "urn:ietf:params:scim:schemas:core:2.0:User",
            "meta": {"resourceType": "ResourceType", "location": "/scim/v2/ResourceTypes/User"},
        },
        {
            "id": "Group",
            "name": "Group",
            "endpoint": "/Groups",
            "schema": "urn:ietf:params:scim:schemas:core:2.0:Group",
            "meta": {"resourceType": "ResourceType", "location": "/scim/v2/ResourceTypes/Group"},
        },
    ]
    return JSONResponse(
        {
            "schemas": [SCIM_LIST_SCHEMA],
            "totalResults": len(resources),
            "startIndex": 1,
            "itemsPerPage": len(resources),
            "Resources": resources,
        }
    )


# ── Users ───────────────────────────────────────────────────────────────────


@router.get("/Users")
async def list_scim_users(
    request: Request,
    filter: str | None = None,
    start_index: int = Query(default=1, ge=1, alias="startIndex"),
    count: int = Query(default=100, ge=0, le=500),
) -> Response:
    try:
        _authenticate_scim(request)
        return JSONResponse(
            _service().scim_list_users(filter_expr=filter, start_index=start_index, count=count)
        )
    except Exception as exc:
        return _error_response(exc)


@router.post("/Users")
async def create_scim_user(request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        resource = _service().scim_create_user(token, payload)
    except Exception as exc:
        return _error_response(exc)
    return JSONResponse(
        status_code=201,
        content=resource,
        headers={"Location": f"/scim/v2/Users/{resource['id']}"},
    )


@router.get("/Users/{user_id}")
async def get_scim_user(user_id: str, request: Request) -> Response:
    try:
        _authenticate_scim(request)
        return JSONResponse(_service().scim_get_user(user_id))
    except Exception as exc:
        return _error_response(exc)


@router.put("/Users/{user_id}")
async def put_scim_user(user_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        return JSONResponse(_service().scim_update_user(token, user_id, payload, patch=False))
    except Exception as exc:
        return _error_response(exc)


@router.patch("/Users/{user_id}")
async def patch_scim_user(user_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        return JSONResponse(_service().scim_update_user(token, user_id, payload, patch=True))
    except Exception as exc:
        return _error_response(exc)


@router.delete("/Users/{user_id}")
async def delete_scim_user(user_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        _service().scim_deactivate_user(token, user_id)
    except Exception as exc:
        return _error_response(exc)
    return Response(status_code=204)


# ── Groups ──────────────────────────────────────────────────────────────────


@router.get("/Groups")
async def list_scim_groups(
    request: Request,
    filter: str | None = None,
    start_index: int = Query(default=1, ge=1, alias="startIndex"),
    count: int = Query(default=100, ge=0, le=500),
) -> Response:
    try:
        _authenticate_scim(request)
        return JSONResponse(
            _service().scim_list_groups(filter_expr=filter, start_index=start_index, count=count)
        )
    except Exception as exc:
        return _error_response(exc)


@router.post("/Groups")
async def create_scim_group(request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        resource = _service().scim_create_group(token, payload)
    except Exception as exc:
        return _error_response(exc)
    return JSONResponse(
        status_code=201,
        content=resource,
        headers={"Location": f"/scim/v2/Groups/{resource['id']}"},
    )


@router.get("/Groups/{group_id}")
async def get_scim_group(group_id: str, request: Request) -> Response:
    try:
        _authenticate_scim(request)
        return JSONResponse(_service().scim_get_group(group_id))
    except Exception as exc:
        return _error_response(exc)


@router.put("/Groups/{group_id}")
async def put_scim_group(group_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        return JSONResponse(_service().scim_update_group(token, group_id, payload, patch=False))
    except Exception as exc:
        return _error_response(exc)


@router.patch("/Groups/{group_id}")
async def patch_scim_group(group_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        payload = await _read_scim_object(request)
        return JSONResponse(_service().scim_update_group(token, group_id, payload, patch=True))
    except Exception as exc:
        return _error_response(exc)


@router.delete("/Groups/{group_id}")
async def delete_scim_group(group_id: str, request: Request) -> Response:
    try:
        token = _authenticate_scim(request)
        _service().scim_delete_group(token, group_id)
    except Exception as exc:
        return _error_response(exc)
    return Response(status_code=204)
