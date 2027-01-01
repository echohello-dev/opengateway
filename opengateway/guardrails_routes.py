"""Admin API for deterministic guardrail rules under ``/admin/v1/guardrails``."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from opengateway.audit import record_audit_event
from opengateway.config import get_settings
from opengateway.control_plane.auth import require_scope
from opengateway.control_plane.principal import AdminPrincipal
from opengateway.errors import GatewayError, InvalidRequestError
from opengateway.guardrails import (
    config_rules,
    delete_runtime_rule,
    effective_rules,
    get_rule,
    parse_rule,
    save_runtime_rule,
)
from opengateway.request_validation import read_json_object

router = APIRouter(prefix="/admin/v1", tags=["guardrails"])


def _source(rule_id: str) -> str:
    configured = {rule.id for rule in config_rules(get_settings())}
    return "config" if rule_id in configured else "runtime"


def _rule_response(rule: Any) -> dict[str, Any]:
    payload: dict[str, Any] = dict(rule.public_dict())
    payload["source"] = _source(rule.id)
    return payload


@router.get("/guardrails")
async def list_guardrails(
    _principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    settings = get_settings()
    return {
        "guardrails": [_rule_response(rule) for rule in effective_rules(settings)],
        "execution": settings.guardrail_execution,
    }


@router.get("/guardrails/{rule_id}")
async def get_guardrail(
    rule_id: str,
    _principal: AdminPrincipal = Depends(require_scope("policies:read")),
) -> dict[str, Any]:
    rule = get_rule(rule_id)
    if rule is None:
        raise GatewayError(f"guardrail not found: {rule_id}", code="not_found")
    return {"guardrail": _rule_response(rule)}


@router.post("/guardrails")
async def create_guardrail(
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> JSONResponse:
    body = await read_json_object(request)
    rule_id = body.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise InvalidRequestError("guardrail id is required")
    if get_rule(rule_id) is not None:
        raise InvalidRequestError(f"guardrail already exists: {rule_id}")
    rule = save_runtime_rule(body)
    record_audit_event(
        principal.id,
        "guardrail.create",
        rule.id,
        details={"stage": rule.stage, "plugin": rule.plugin, "mode": rule.mode},
    )
    return JSONResponse(status_code=201, content={"guardrail": _rule_response(rule)})


@router.put("/guardrails/{rule_id}")
async def upsert_guardrail(
    rule_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    body = await read_json_object(request)
    if "id" in body and body.get("id") != rule_id:
        raise InvalidRequestError("body id must match the path rule id")
    payload = dict(body)
    payload["id"] = rule_id
    parse_rule(payload)
    rule = save_runtime_rule(payload)
    record_audit_event(
        principal.id,
        "guardrail.update",
        rule.id,
        details={"stage": rule.stage, "plugin": rule.plugin, "mode": rule.mode},
    )
    return {"guardrail": _rule_response(rule)}


@router.patch("/guardrails/{rule_id}")
async def update_guardrail(
    rule_id: str,
    request: Request,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    existing = get_rule(rule_id)
    if existing is None:
        raise GatewayError(f"guardrail not found: {rule_id}", code="not_found")
    body = await read_json_object(request)
    merged = existing.public_dict()
    merged.update(body)
    merged["id"] = rule_id
    parse_rule(merged)
    rule = save_runtime_rule(merged)
    record_audit_event(
        principal.id,
        "guardrail.update",
        rule.id,
        details={"stage": rule.stage, "plugin": rule.plugin, "mode": rule.mode},
    )
    return {"guardrail": _rule_response(rule)}


@router.delete("/guardrails/{rule_id}")
async def delete_guardrail(
    rule_id: str,
    principal: AdminPrincipal = Depends(require_scope("policies:write")),
) -> dict[str, Any]:
    if get_rule(rule_id) is None:
        raise GatewayError(f"guardrail not found: {rule_id}", code="not_found")
    deleted = delete_runtime_rule(rule_id)
    if not deleted:
        raise InvalidRequestError(
            f"guardrail {rule_id!r} comes from GUARDRAILS_JSON; remove it from configuration"
        )
    record_audit_event(principal.id, "guardrail.delete", rule_id)
    return {"deleted": True, "id": rule_id}
