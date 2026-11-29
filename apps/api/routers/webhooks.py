# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Webhook endpoint management CRUD."""

import secrets as stdlib_secrets
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings
from packages.core.enums import AuditAction, WebhookAuthMode

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..auth.access_audit import record_access_denied
from ..auth.org_resolution import effective_org_roles
from ..auth.permissions import lookup_permission
from ..auth.principal import Principal
from ..auth.step_up import step_up_challenge, step_up_refusal
from ..db import async_session_factory, get_db
from ..models import (
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
    Secret as SecretModel,
    WebhookDelivery as WebhookDeliveryModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    WebhookDeliveryRead,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointListItem,
    WebhookEndpointUpdate,
    WebhookRotateSecretRequest,
    WebhookTestResponse,
)
from ..tenancy import OrgContext
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# Fields to include in audit log snapshots
WEBHOOK_AUDIT_FIELDS = [
    "id",
    "name",
    "enabled",
    "auth_mode",
    "secret_id",
    "flow_id",
    "flow_version",
    "rate_limit_per_minute",
]


async def _require_secret_change_authority(
    http_request: Request, principal: Principal, org: OrgContext, webhook_id: UUID
) -> None:
    """Refuse a secret change the endpoint's rotate-secret route would refuse.

    ``PATCH /webhooks/{id}`` runs under ``webhook:manage`` (editor). Changing
    which secret verifies the endpoint is what ``POST /webhooks/{id}/rotate-secret``
    (``webhook:rotate_secret``, admin) is for, so an edit that changes
    ``secret_id`` must pass that route's rule as the middleware would apply it:
    its route and action overrides, and its step-up requirement. A refusal is
    recorded like the middleware's own.
    """
    rule = lookup_permission("POST", f"/webhooks/{webhook_id}/rotate-secret")
    roles = effective_org_roles(principal, org)
    allowed = rule is not None and (
        rule.policy == "authenticated"
        or (rule.policy == "roles" and bool(roles & rule.required_roles))
    )
    if not allowed:
        detail = "Changing a webhook endpoint's secret needs the webhook:rotate_secret permission"
        await _deny_secret_change(
            http_request, rule, org, roles, 403, "webhook_secret_change", detail
        )
        raise HTTPException(status_code=403, detail=detail)

    if rule is None or not rule.step_up:
        return
    refusal = step_up_refusal(principal, getattr(http_request.state, "auth_method", None))
    if refusal is None:
        return
    if refusal in ("no_principal", "token"):
        detail = (
            "This action needs a fresh sign-in, which an access token or a "
            "service account cannot give"
        )
        await _deny_secret_change(http_request, rule, org, roles, 403, "step_up_token", detail)
        raise HTTPException(status_code=403, detail=detail)
    max_age = get_settings().step_up_max_age_seconds
    # The web app signs the user in again on this challenge and repeats the
    # request, as for any route that needs a fresh sign-in.
    raise HTTPException(
        status_code=401,
        detail="This action needs a fresh sign-in",
        headers={"WWW-Authenticate": step_up_challenge(max_age)},
    )


async def _deny_secret_change(
    http_request: Request,
    rule: Any,
    org: OrgContext,
    roles: frozenset[str],
    status_code: int,
    reason: str,
    detail: str,
) -> None:
    """Record a refused secret change as the middleware records its refusals."""
    await record_access_denied(
        http_request,
        rule,
        status_code=status_code,
        reason=reason,
        detail=detail,
        org_id=org.org_id,
        required_roles=rule.required_roles if rule is not None else (),
        effective_roles=roles,
        session_factory=async_session_factory,
    )


def _require_secret_for_auth_mode(auth_mode: WebhookAuthMode, secret_id: UUID | None) -> None:
    if (
        auth_mode
        in {WebhookAuthMode.HMAC_SHA256, WebhookAuthMode.HMAC_SHA512, WebhookAuthMode.BEARER}
        and secret_id is None
    ):
        raise HTTPException(
            status_code=422,
            detail=f"secret_id is required for {auth_mode.value}",
        )


async def _resolve_flow(
    db: AsyncSession,
    flow_id: UUID,
    org: OrgContext,
    *,
    for_update: bool = False,
) -> FlowDefinitionModel:
    # Webhook endpoints may target the caller's own flows and — read-only —
    # the designated shared org's flows; triggered runs execute as the
    # endpoint's org either way.
    query = select(FlowDefinitionModel).where(
        FlowDefinitionModel.id == flow_id,
        org_read_filter(FlowDefinitionModel, org),
    )
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    flow = result.scalar_one_or_none()

    if flow is None or flow.deleted_at is not None:
        raise HTTPException(
            status_code=404,
            detail=f"Flow not found: {flow_id}",
        )

    return flow


async def _validate_endpoint_flow_version(
    db: AsyncSession, flow_id: UUID | None, flow_version: int | None, org: OrgContext
) -> None:
    if flow_version is None or flow_id is None:
        return

    flow = await _resolve_flow(db, flow_id, org)
    version_row = await db.execute(
        select(FlowDefinitionVersionModel.flow_id).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == flow_version,
        )
    )
    if version_row.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=404,
            detail=(f"Committed flow version {flow_version} not found for flow '{flow.name}'"),
        )


async def _resolve_flow_name(db: AsyncSession, flow_id: UUID | None) -> str | None:
    if flow_id is None:
        return None
    result = await db.execute(
        select(FlowDefinitionModel.name).where(FlowDefinitionModel.id == flow_id)
    )
    return result.scalar_one_or_none()


async def _build_webhook_endpoint_response(
    db: AsyncSession,
    endpoint: WebhookEndpointModel,
) -> WebhookEndpoint:
    return WebhookEndpoint(
        id=endpoint.id,
        name=endpoint.name,
        description=endpoint.description,
        enabled=endpoint.enabled,
        path_token=endpoint.path_token,
        secret_id=endpoint.secret_id,
        auth_mode=endpoint.auth_mode,
        flow_id=endpoint.flow_id,
        flow_name=await _resolve_flow_name(db, endpoint.flow_id),
        flow_version=endpoint.flow_version,
        replay_window_seconds=endpoint.replay_window_seconds,
        rate_limit_per_minute=endpoint.rate_limit_per_minute,
        allowed_source_ips_json=endpoint.allowed_source_ips_json,
        allowed_source_ips=endpoint.allowed_source_ips_json,
        payload_mapping_json=endpoint.payload_mapping_json,
        last_triggered_at=endpoint.last_triggered_at,
        created_at=endpoint.created_at,
        updated_at=endpoint.updated_at,
        created_by=endpoint.created_by,
        updated_by=endpoint.updated_by,
        deleted_at=endpoint.deleted_at,
        deleted_by=endpoint.deleted_by,
        shared=is_shared_org_row(endpoint),
    )


async def _get_endpoint_in_org(
    db: AsyncSession, webhook_id: UUID, org: OrgContext, *, readable: bool = False
) -> WebhookEndpointModel | None:
    """Fetch an endpoint by id within the active org (db.get would bypass scoping).

    ``readable`` additionally admits the designated shared org's endpoints
    (view endpoints only; mutations and secret rotation stay strict).
    """
    criterion = (
        org_read_filter(WebhookEndpointModel, org)
        if readable
        else org_filter(WebhookEndpointModel, org)
    )
    result = await db.execute(
        select(WebhookEndpointModel).where(WebhookEndpointModel.id == webhook_id, criterion)
    )
    return result.scalar_one_or_none()


async def _get_secret_in_org(db: AsyncSession, secret_id: UUID, org: OrgContext):
    """Fetch a secret by id within the active org (cross-org refs read as missing)."""
    result = await db.execute(
        select(SecretModel).where(SecretModel.id == secret_id, org_filter(SecretModel, org))
    )
    return result.scalar_one_or_none()


@router.get(
    "",
    response_model=list[WebhookEndpointListItem],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_webhooks(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = False,
) -> list[WebhookEndpointListItem]:
    """List the active organization's webhook endpoints.

    By default, soft-deleted endpoints are hidden.
    Use include_deleted=true to include both active and deleted endpoints.
    """
    query = (
        select(WebhookEndpointModel)
        .where(org_read_filter(WebhookEndpointModel, org))
        .order_by(
            WebhookEndpointModel.created_at.desc(),
            WebhookEndpointModel.id.desc(),
        )
    )

    if not include_deleted:
        query = query.where(WebhookEndpointModel.deleted_at.is_(None))

    result = await db.execute(query)
    endpoints = result.scalars().all()

    flow_ids = {endpoint.flow_id for endpoint in endpoints if endpoint.flow_id is not None}
    flow_name_by_id: dict[UUID, str] = {}
    if flow_ids:
        flows_result = await db.execute(
            select(FlowDefinitionModel.id, FlowDefinitionModel.name).where(
                FlowDefinitionModel.id.in_(flow_ids)
            )
        )
        flow_name_by_id = {fid: name for fid, name in flows_result.all()}

    return [
        WebhookEndpointListItem(
            id=endpoint.id,
            name=endpoint.name,
            enabled=endpoint.enabled,
            flow_id=endpoint.flow_id,
            flow_name=flow_name_by_id.get(endpoint.flow_id) if endpoint.flow_id else None,
            flow_version=endpoint.flow_version,
            auth_mode=endpoint.auth_mode,
            last_triggered_at=endpoint.last_triggered_at,
            created_at=endpoint.created_at,
            deleted_at=endpoint.deleted_at,
            shared=is_shared_org_row(endpoint),
        )
        for endpoint in endpoints
    ]


@router.get(
    "/{webhook_id}",
    response_model=WebhookEndpoint,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_webhook(
    webhook_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> WebhookEndpoint:
    """Get a webhook endpoint by ID (own org, or the shared org view-only)."""
    endpoint = await _get_endpoint_in_org(db, webhook_id, org, readable=True)
    if not endpoint or endpoint.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    return await _build_webhook_endpoint_response(db, endpoint)


@router.post(
    "",
    response_model=WebhookEndpoint,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_webhook(
    request: WebhookEndpointCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> WebhookEndpoint:
    """Create a new webhook endpoint.

    Generates a unique path_token for the public trigger URL.
    """
    actor_sub, actor_username = get_actor_info(principal)

    # Validate the target flow exists (row lock serializes vs. flow delete)
    await _resolve_flow(db, request.flow_id, org, for_update=True)
    await _validate_endpoint_flow_version(db, request.flow_id, request.flow_version, org)

    # Validate secret if provided (must live in the same org)
    if request.secret_id:
        secret = await _get_secret_in_org(db, request.secret_id, org)
        if not secret:
            raise HTTPException(status_code=404, detail="Secret not found")
    else:
        _require_secret_for_auth_mode(request.auth_mode, request.secret_id)

    endpoint = WebhookEndpointModel(
        name=request.name,
        org_id=org.org_id,
        description=request.description,
        enabled=request.enabled,
        path_token=stdlib_secrets.token_urlsafe(32),
        secret_id=request.secret_id,
        auth_mode=request.auth_mode,
        flow_id=request.flow_id,
        flow_version=request.flow_version,
        replay_window_seconds=request.replay_window_seconds,
        rate_limit_per_minute=request.rate_limit_per_minute,
        allowed_source_ips_json=request.allowed_source_ips,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )

    db.add(endpoint)
    await db.flush()

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(endpoint)
    return await _build_webhook_endpoint_response(db, endpoint)


@router.patch(
    "/{webhook_id}",
    response_model=WebhookEndpoint,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_webhook(
    webhook_id: UUID,
    request: WebhookEndpointUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
) -> WebhookEndpoint:
    """Update a webhook endpoint."""
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint or endpoint.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")

    fields_set = request.model_fields_set
    before_state = entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    if request.name is not None:
        endpoint.name = request.name
    if "description" in fields_set:
        endpoint.description = request.description

    if request.flow_id is not None:
        await _resolve_flow(db, request.flow_id, org, for_update=True)
        if endpoint.flow_version is not None and "flow_version" not in fields_set:
            await _validate_endpoint_flow_version(db, request.flow_id, endpoint.flow_version, org)
        endpoint.flow_id = request.flow_id

    if "secret_id" in fields_set:
        if request.secret_id != endpoint.secret_id:
            # Re-pointing the endpoint at another secret is what rotate-secret does,
            # so it takes that action's authority here too (admin by default).
            await _require_secret_change_authority(http_request, principal, org, webhook_id)
        if request.secret_id is None:
            endpoint.secret_id = None
        else:
            secret = await _get_secret_in_org(db, request.secret_id, org)
            if not secret:
                raise HTTPException(status_code=404, detail="Secret not found")
            endpoint.secret_id = request.secret_id

    effective_auth_mode = endpoint.auth_mode
    effective_secret_id = endpoint.secret_id
    _require_secret_for_auth_mode(effective_auth_mode, effective_secret_id)
    if "flow_version" in fields_set:
        endpoint.flow_version = request.flow_version
        if endpoint.flow_version is not None:
            effective_flow_id = request.flow_id if request.flow_id is not None else endpoint.flow_id
            await _validate_endpoint_flow_version(db, effective_flow_id, endpoint.flow_version, org)
    if request.replay_window_seconds is not None:
        endpoint.replay_window_seconds = request.replay_window_seconds
    if request.rate_limit_per_minute is not None:
        endpoint.rate_limit_per_minute = request.rate_limit_per_minute
    if "allowed_source_ips" in fields_set:
        endpoint.allowed_source_ips_json = request.allowed_source_ips
    if request.enabled is not None:
        endpoint.enabled = request.enabled

    endpoint.updated_at = datetime.now(UTC)
    endpoint.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(endpoint)
    return await _build_webhook_endpoint_response(db, endpoint)


@router.delete(
    "/{webhook_id}",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_webhook(
    webhook_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a webhook endpoint."""
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    if endpoint.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS)

    endpoint.deleted_at = datetime.now(UTC)
    endpoint.deleted_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()


@router.post(
    "/{webhook_id}/restore",
    response_model=WebhookEndpoint,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_webhook(
    webhook_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> WebhookEndpoint:
    """Restore a soft-deleted webhook endpoint."""
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    if endpoint.deleted_at is None:
        raise HTTPException(status_code=400, detail="Webhook endpoint is not deleted")

    actor_sub, actor_username = get_actor_info(principal)

    endpoint.deleted_at = None
    endpoint.deleted_by = None
    endpoint.updated_at = datetime.now(UTC)
    endpoint.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS),
        entity=endpoint,
    )

    await db.commit()
    await db.refresh(endpoint)
    return await _build_webhook_endpoint_response(db, endpoint)


@router.delete(
    "/{webhook_id}/permanent",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def permanent_delete_webhook(
    webhook_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted webhook endpoint.

    Must be soft-deleted first. This action is irreversible.
    """
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    if endpoint.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Webhook endpoint must be soft-deleted first.",
        )

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(endpoint)
    await db.commit()


@router.post(
    "/{webhook_id}/rotate-secret",
    response_model=WebhookEndpoint,
    responses=AUTH_ERROR_RESPONSES,
)
async def rotate_webhook_secret(
    webhook_id: UUID,
    request: WebhookRotateSecretRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> WebhookEndpoint:
    """Rotate the HMAC secret for a webhook endpoint."""
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint or endpoint.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")

    # Validate the new secret exists
    secret = await _get_secret_in_org(db, request.new_secret_id, org)
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS)

    endpoint.secret_id = request.new_secret_id
    endpoint.updated_at = datetime.now(UTC)
    endpoint.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=AuditAction.ROTATE,
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(endpoint, WEBHOOK_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(endpoint)
    return await _build_webhook_endpoint_response(db, endpoint)


@router.post(
    "/{webhook_id}/test",
    response_model=WebhookTestResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def validate_webhook(
    webhook_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> WebhookTestResponse:
    """Dry-run validation of a webhook endpoint configuration.

    Checks that the linked flow and secret are resolvable without triggering.
    """
    endpoint = await _get_endpoint_in_org(db, webhook_id, org)
    if not endpoint or endpoint.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")

    checks: dict[str, bool] = {}
    errors: list[str] = []

    if endpoint.flow_id is None:
        checks["flow_exists"] = False
        errors.append("No flow linked")
    else:
        flow_result = await db.execute(
            select(FlowDefinitionModel).where(
                FlowDefinitionModel.id == endpoint.flow_id,
                org_read_filter(FlowDefinitionModel, org),
            )
        )
        flow = flow_result.scalar_one_or_none()
        checks["flow_exists"] = flow is not None and flow.deleted_at is None
        if not checks["flow_exists"]:
            errors.append("Linked flow was not found or deleted")

    # Check secret for auth modes that require secret material.
    if endpoint.auth_mode in {
        WebhookAuthMode.HMAC_SHA256,
        WebhookAuthMode.HMAC_SHA512,
        WebhookAuthMode.BEARER,
    }:
        if endpoint.secret_id:
            secret = await _get_secret_in_org(db, endpoint.secret_id, org)
            checks["secret_resolvable"] = secret is not None
            if not checks["secret_resolvable"]:
                errors.append("Linked secret not found")
        else:
            checks["secret_resolvable"] = False
            if endpoint.auth_mode in {WebhookAuthMode.HMAC_SHA256, WebhookAuthMode.HMAC_SHA512}:
                errors.append("No HMAC secret configured")
            else:
                errors.append("No bearer token secret configured")
    else:
        checks["secret_resolvable"] = True

    valid = all(checks.values())
    return WebhookTestResponse(valid=valid, checks=checks, errors=errors)


@router.get(
    "/{webhook_id}/deliveries",
    response_model=list[WebhookDeliveryRead],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_deliveries(
    webhook_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[WebhookDeliveryRead]:
    """List delivery log entries for a webhook endpoint.

    Soft-deleted endpoints keep their delivery log and are served here too.
    """
    # The delivery log records what this endpoint received, so it outlives the
    # endpoint. Everything that acts on one keeps rejecting a deleted endpoint.
    endpoint = await _get_endpoint_in_org(db, webhook_id, org, readable=True)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")

    result = await db.execute(
        select(WebhookDeliveryModel)
        .where(WebhookDeliveryModel.webhook_endpoint_id == webhook_id)
        .order_by(WebhookDeliveryModel.created_at.desc(), WebhookDeliveryModel.id.desc())
        .limit(limit)
        .offset(offset)
    )
    deliveries = result.scalars().all()
    return [WebhookDeliveryRead.model_validate(d) for d in deliveries]
