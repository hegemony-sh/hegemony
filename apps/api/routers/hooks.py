# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Public webhook trigger endpoint."""

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings
from packages.core.enums import WebhookAuthMode

from ..audit import emit_audit_log
from ..audit_context import mask_source_ip
from ..db import get_db
from ..models import Secret as SecretModel, WebhookEndpoint as WebhookEndpointModel
from ..routers.secrets import _get_backend_by_id
from ..schemas import ErrorDetail, WebhookDuplicateResponse, WebhookTriggerResponse
from ..services.secret_clients import get_backend_client_for
from ..services.webhooks import (
    check_global_ingress_limit,
    check_ingress_limit,
    global_ingress_retry_headers,
    ingress_retry_headers,
    process_webhook_trigger,
)
from ..utils.request_body import read_bounded_body

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hooks", tags=["hooks"])

WEBHOOK_TRIGGER_RESPONSES = {
    400: {"description": "Invalid request/Content-Length", "model": ErrorDetail},
    401: {"description": "Invalid signature/authentication", "model": ErrorDetail},
    403: {"description": "Source IP not allowed", "model": ErrorDetail},
    404: {"description": "Webhook endpoint not found", "model": ErrorDetail},
    409: {"description": "Duplicate idempotency key", "model": WebhookDuplicateResponse},
    413: {"description": "Webhook payload too large", "model": ErrorDetail},
    422: {"description": "Webhook trigger rejected", "model": ErrorDetail},
    429: {
        "description": "Rate limit exceeded",
        "model": ErrorDetail,
        "headers": {
            "Retry-After": {
                "description": (
                    "Seconds to wait before retrying. Absent when the flow is at its "
                    "concurrent-run limit, since no one knows when a run will finish."
                ),
                "schema": {"type": "string", "example": "1"},
            }
        },
    },
    503: {"description": "Webhook secret backend unavailable", "model": ErrorDetail},
}


def _pick_secret_value(secret_data: dict[str, Any]) -> str | None:
    preferred_keys = ("value", "secret", "hmac", "hmac_key", "token", "key")
    for key in preferred_keys:
        value = secret_data.get(key)
        if value is not None:
            return str(value)

    if len(secret_data) == 1:
        only_value = next(iter(secret_data.values()))
        if only_value is not None:
            return str(only_value)

    return None


async def _resolve_webhook_secret_value(
    db: AsyncSession,
    endpoint: WebhookEndpointModel,
) -> str:
    if endpoint.secret_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Webhook endpoint is misconfigured: secret_id is missing for an "
                "authenticated webhook (HMAC or bearer)."
            ),
        )

    secret = await db.get(SecretModel, endpoint.secret_id)
    if secret is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret metadata not found",
        )
    if secret.backend_id is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret backend reference is missing",
        )

    backend = await _get_backend_by_id(db, secret.backend_id)
    if backend is None or not backend.enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret backend is unavailable",
        )

    backend_client = await get_backend_client_for(db, backend)
    if backend_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to initialize webhook secret backend",
        )

    try:
        secret_data = await asyncio.to_thread(backend_client.read, secret.folder)
    except Exception:
        logger.exception(
            "Failed reading webhook secret from backend", extra={"secret_id": str(secret.id)}
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to resolve webhook secret from backend",
        ) from None

    if not isinstance(secret_data, dict) or not secret_data:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret is empty or unreadable",
        )

    secret_value = _pick_secret_value(secret_data)
    if secret_value is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Webhook secret value is missing. "
                "Expected one of keys: value, secret, hmac, hmac_key, token, key"
            ),
        )

    return secret_value


def _safe_error_detail(status_code: int, fallback: str | None) -> str:
    if status_code == 422 and fallback:
        # 422 payload/shape validation errors are actionable for callers.
        return fallback

    messages = {
        401: "Unauthorized webhook request",
        403: "Source IP not allowed",
        404: "Webhook endpoint not found",
        409: "Duplicate request",
        413: "Payload too large",
        429: "Rate limit exceeded",
        503: "Webhook service temporarily unavailable",
    }
    return messages.get(status_code, fallback or "Webhook request rejected")


@router.post(
    "/{path_token}",
    response_model=WebhookTriggerResponse,
    status_code=202,
    responses=WEBHOOK_TRIGGER_RESPONSES,
)
async def trigger_webhook(
    path_token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> WebhookTriggerResponse | JSONResponse:
    """Receive an inbound webhook trigger.

    This is a public endpoint (no JWT required). Authentication is handled via
    HMAC signature verification in the service layer.
    """
    settings = get_settings()

    # Instance-wide backstop, charged before the endpoint lookup so a flood
    # aimed at the public path does not cost a query per request. The
    # per-endpoint budget below cannot cover this: sizing it needs the endpoint
    # row, which is what the lookup fetches.
    if not check_global_ingress_limit(settings.webhook_global_ingress_per_minute):
        logger.warning(
            "Webhook global ingress limit exceeded",
            extra={
                "source_ip_masked": mask_source_ip(request.client.host if request.client else None),
                "global_budget_per_minute": settings.webhook_global_ingress_per_minute,
            },
        )
        return JSONResponse(
            status_code=429,
            content={"detail": _safe_error_detail(429, None)},
            headers=global_ingress_retry_headers(),
        )

    # Look up endpoint by path token
    result = await db.execute(
        select(WebhookEndpointModel).where(WebhookEndpointModel.path_token == path_token)
    )
    endpoint = result.scalars().first()

    if not endpoint or endpoint.deleted_at is not None or not endpoint.enabled:
        raise HTTPException(status_code=404, detail="Not found")

    # Ingress shedding, before anything expensive.
    #
    # Deliberately ahead of the body read and of _resolve_webhook_secret_value
    # (which can call out to the secret backend), and ahead of every
    # create_delivery write in the service layer. The per-endpoint rate limit
    # inside process_webhook_trigger runs only after a request authenticates
    # and is found not to be a duplicate, so replayed or unsigned traffic costs
    # database and secret-backend work while spending no tokens.
    #
    # No delivery row is written for a shed request: recording it is the
    # database write this guard exists to avoid.
    ingress_budget = endpoint.rate_limit_per_minute * settings.webhook_ingress_limit_multiplier
    if not check_ingress_limit(endpoint.id, ingress_budget):
        logger.warning(
            "Webhook ingress limit exceeded",
            extra={
                "webhook_endpoint_id": str(endpoint.id),
                "source_ip_masked": mask_source_ip(request.client.host if request.client else None),
                "ingress_budget_per_minute": ingress_budget,
            },
        )
        # Same helper the rest of the rejection paths use, so the payload
        # matches the 429 documented in WEBHOOK_TRIGGER_RESPONSES rather than
        # drifting into a second wording for the same status.
        return JSONResponse(
            status_code=429,
            content={"detail": _safe_error_detail(429, None)},
            headers=ingress_retry_headers(endpoint.id),
        )

    # Read raw body and headers
    raw_body = await read_bounded_body(request, settings.webhook_max_body_bytes)
    timestamp = request.headers.get("X-Hegemony-Timestamp")
    signature = request.headers.get("X-Hegemony-Signature")
    # NetBox's own webhook signature (auth mode hmac_sha512).
    hook_signature = request.headers.get("X-Hook-Signature")
    auth_header = request.headers.get("Authorization")
    idempotency_key = request.headers.get("X-Idempotency-Key")
    source_ip = request.client.host if request.client else None
    masked_source_ip = mask_source_ip(source_ip)

    # Resolve secret value for HMAC verification
    secret_value: str | None = None
    if endpoint.auth_mode in (
        WebhookAuthMode.HMAC_SHA256,
        WebhookAuthMode.HMAC_SHA512,
        WebhookAuthMode.BEARER,
    ):
        secret_value = await _resolve_webhook_secret_value(db, endpoint)

    response_headers: dict[str, str] = {}
    response, delivery, status_code = await process_webhook_trigger(
        db,
        endpoint,
        raw_body=raw_body,
        timestamp=timestamp,
        signature=signature,
        auth_header=auth_header,
        idempotency_key=idempotency_key,
        source_ip=source_ip,
        resolve_secret_value=secret_value,
        hook_signature=hook_signature,
        response_headers=response_headers,
    )

    log_ctx: dict[str, Any] = {
        "webhook_endpoint_id": str(endpoint.id),
        "delivery_id": str(delivery.id),
        "source_ip_masked": masked_source_ip,
    }

    if status_code == 409:
        # Duplicate — return existing delivery info
        representative_run_id = delivery.run_ids[0] if delivery.run_ids else None
        await emit_audit_log(
            db=db,
            event_type="webhook.duplicate",
            action="trigger",
            outcome="conflict",
            resource_type="webhook_endpoint",
            resource_id=str(endpoint.id),
            org_id=endpoint.org_id,
            extra_details={
                "delivery_id": str(delivery.id),
                "run_id": str(representative_run_id) if representative_run_id else None,
                "source_ip_masked": masked_source_ip,
            },
        )
        await db.commit()
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Duplicate request",
                "delivery_id": str(delivery.id),
                "run_id": str(representative_run_id) if representative_run_id else None,
            },
        )

    if response is None:
        # Verification/processing failed — delivery was already recorded
        await emit_audit_log(
            db=db,
            event_type="webhook.rejected",
            action="trigger",
            outcome="failure",
            resource_type="webhook_endpoint",
            resource_id=str(endpoint.id),
            org_id=endpoint.org_id,
            extra_details={
                "delivery_id": str(delivery.id),
                "status_code": status_code,
                "error": _safe_error_detail(status_code, delivery.error_detail),
                "source_ip_masked": masked_source_ip,
            },
        )
        await db.commit()
        logger.warning(
            "Webhook trigger rejected",
            extra={
                **log_ctx,
                "status": status_code,
                "internal_error_detail": delivery.error_detail,
            },
        )
        raise HTTPException(
            status_code=status_code,
            detail=_safe_error_detail(status_code, delivery.error_detail),
            headers=response_headers or None,
        )

    # Success
    await emit_audit_log(
        db=db,
        event_type="webhook.triggered",
        action="trigger",
        outcome="success",
        resource_type="webhook_endpoint",
        resource_id=str(endpoint.id),
        org_id=endpoint.org_id,
        extra_details={
            "delivery_id": str(delivery.id),
            "run_ids": [str(item.run_id) for item in response.triggered_runs],
            "workflow_ids": [item.workflow_id for item in response.triggered_runs],
            "source_ip_masked": masked_source_ip,
        },
    )
    await db.commit()

    logger.info(
        "Webhook trigger accepted",
        extra={**log_ctx, "run_ids": [str(item.run_id) for item in response.triggered_runs]},
    )
    return response
