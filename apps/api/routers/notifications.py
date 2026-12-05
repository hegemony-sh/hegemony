# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Notification destination endpoints.

Provides CRUD for notification destinations and a test endpoint.
Destinations are where notifications are sent (Email, Shoutrrr, Outgoing Webhook).
"""

import json
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import NotificationDestinationType
from packages.core.templates import contains_jinja

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import NotificationDestination as NotificationDestinationModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ApprovalNotificationTemplates,
    FlowNotificationDefaultsResponse,
    NotificationDestination,
    NotificationDestinationCreate,
    NotificationDestinationListItem,
    NotificationDestinationTypeInfo,
    NotificationDestinationTypesResponse,
    NotificationDestinationUpdate,
    NotificationTestResult,
)
from ..services.flow_notification_templates import flow_notification_default_templates
from ..services.notification_credentials import (
    credential_field_error_message,
    credential_field_errors,
    redact_destination_config,
)
from ..services.notification_registry import (
    list_destination_types,
    preset_destination_type_error,
)
from ..tenancy_orm import is_shared_org_row
from ..utils.pem import certificate_bundle_problem

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get(
    "/flow-defaults",
    response_model=FlowNotificationDefaultsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_flow_notification_defaults() -> FlowNotificationDefaultsResponse:
    """Return the default flow-level notification message templates.

    Flow Settings fetches these to prefill/reset the per-flow notification
    template override instead of duplicating the constants client-side.
    """
    return FlowNotificationDefaultsResponse(
        notification_templates=ApprovalNotificationTemplates(
            **flow_notification_default_templates()
        )
    )


@router.get(
    "/destination-types",
    response_model=NotificationDestinationTypesResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_destination_types() -> NotificationDestinationTypesResponse:
    """List available destination types: built-ins plus installed plugin types.

    The destination form uses this to populate the type selector and, for plugin types,
    to render a config form from each type's ``config_schema``.
    """
    return NotificationDestinationTypesResponse(
        types=[
            NotificationDestinationTypeInfo(
                destination_type=info.destination_type,
                display_name=info.display_name,
                description=info.description,
                config_schema=info.config_schema,
                base_transport=info.base_transport,
            )
            for info in list_destination_types()
        ]
    )


_HTTP_HEADER_TOKEN_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# Fields to include in audit log snapshots
NOTIFICATION_DEST_AUDIT_FIELDS = [
    "id",
    "name",
    "type",
    "enabled",
    "config_json",
]


_VALID_SIGNING_ALGORITHMS = {"hmac-sha256"}
_VALID_SIGNED_CONTENT = {"body", "timestamp_dot_body"}


def _validate_signing_policy(signing: dict) -> None:
    """Validate the 'signing' sub-object of an outgoing webhook config."""
    algorithm = signing.get("algorithm")
    if algorithm not in _VALID_SIGNING_ALGORITHMS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"signing.algorithm must be one of {sorted(_VALID_SIGNING_ALGORITHMS)}; "
                f"got '{algorithm}'"
            ),
        )

    secret_ref = signing.get("secret_ref")
    if not secret_ref or not isinstance(secret_ref, str):
        raise HTTPException(
            status_code=400,
            detail="signing.secret_ref is required and must be a non-empty string",
        )
    sig_header = signing.get("signature_header")
    if not sig_header or not isinstance(sig_header, str):
        raise HTTPException(
            status_code=400,
            detail="signing.signature_header is required and must be a non-empty string",
        )
    if not _HTTP_HEADER_TOKEN_PATTERN.fullmatch(sig_header):
        raise HTTPException(
            status_code=400,
            detail=(f"signing.signature_header '{sig_header}' must match RFC 7230 token format"),
        )

    ts_header = signing.get("timestamp_header")
    if ts_header is not None:
        if not isinstance(ts_header, str) or not ts_header:
            raise HTTPException(
                status_code=400,
                detail="signing.timestamp_header must be a non-empty string if provided",
            )
        if not _HTTP_HEADER_TOKEN_PATTERN.fullmatch(ts_header):
            raise HTTPException(
                status_code=400,
                detail=(f"signing.timestamp_header '{ts_header}' must match RFC 7230 token format"),
            )

    signed_content = signing.get("signed_content", "body")
    if signed_content not in _VALID_SIGNED_CONTENT:
        raise HTTPException(
            status_code=400,
            detail=(
                f"signing.signed_content must be one of {sorted(_VALID_SIGNED_CONTENT)}; "
                f"got '{signed_content}'"
            ),
        )

    if signed_content == "timestamp_dot_body" and ts_header is None:
        raise HTTPException(
            status_code=400,
            detail="signing.timestamp_header is required when signed_content is 'timestamp_dot_body'",
        )

    prefix = signing.get("prefix", "")
    if not isinstance(prefix, str):
        raise HTTPException(
            status_code=400,
            detail="signing.prefix must be a string",
        )


def _validate_literal_webhook_url(url: str) -> None:
    """Reject credential-bearing literal webhook URLs at save time."""
    if contains_jinja(url):
        return

    parsed = urlparse(url)
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(
            status_code=400,
            detail="Outgoing webhook 'url' must not contain credentials; use auth fields instead",
        )
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="Outgoing webhook 'url' must be an http(s) URL with a host",
        )


def _validate_destination_config(
    dest_type: NotificationDestinationType | str, config: dict
) -> None:
    """Validate destination config based on type.

    Built-in types are validated by the rules below. Plugin-supplied types (registered via
    the ``hegemony.notification_providers`` entry-point group) are accepted when known and
    their declared required fields are checked; finer validation is the plugin's concern.
    Unknown types are rejected.
    """
    dest_type_str = (
        dest_type.value if isinstance(dest_type, NotificationDestinationType) else str(dest_type)
    )
    plaintext_fields = credential_field_errors(dest_type_str, config)
    if plaintext_fields:
        raise HTTPException(
            status_code=400, detail=credential_field_error_message(plaintext_fields)
        )
    try:
        dest_type = NotificationDestinationType(dest_type_str)
    except ValueError:
        # Preset (plugin-supplied) type: shared check with the sync import path.
        error = preset_destination_type_error(dest_type_str, config)
        if error is not None:
            raise HTTPException(status_code=400, detail=error) from None
        return

    if dest_type == NotificationDestinationType.EMAIL:
        if not config.get("to"):
            raise HTTPException(
                status_code=400, detail="Email destination requires 'to' field in config"
            )
        # Validate 'to' is a list of strings
        to_value = config.get("to")
        if not isinstance(to_value, list):
            raise HTTPException(
                status_code=400,
                detail="Email 'to' must be a list of email addresses",
            )
        if not all(isinstance(addr, str) and addr for addr in to_value):
            raise HTTPException(
                status_code=400,
                detail="Email 'to' must contain only non-empty string email addresses",
            )
        # Validate 'cc' if provided
        cc_value = config.get("cc")
        if cc_value is not None:
            if not isinstance(cc_value, list):
                raise HTTPException(
                    status_code=400,
                    detail="Email 'cc' must be a list of email addresses",
                )
            if not all(isinstance(addr, str) and addr for addr in cc_value):
                raise HTTPException(
                    status_code=400,
                    detail="Email 'cc' must contain only non-empty string email addresses",
                )

        smtp_ref_keys = [
            "smtp_host_ref",
            "smtp_port_ref",
            "smtp_username_ref",
            "smtp_password_ref",
            "smtp_use_tls_ref",
            "smtp_use_starttls_ref",
        ]
        for key in smtp_ref_keys:
            value = config.get(key)
            if value in (None, ""):
                continue
            if not isinstance(value, str):
                raise HTTPException(
                    status_code=400,
                    detail=f"'{key}' must be a string",
                )
    elif dest_type == NotificationDestinationType.SHOUTRRR:
        url_secret = config.get("url_secret")
        if not url_secret:
            raise HTTPException(
                status_code=400, detail="Shoutrrr destination requires 'url_secret' field in config"
            )
    elif dest_type == NotificationDestinationType.OUTGOING_WEBHOOK:
        # URL is required
        url = config.get("url")
        if not url or not isinstance(url, str):
            raise HTTPException(
                status_code=400,
                detail="Outgoing webhook requires a non-empty 'url' string in config",
            )
        config["url"] = url.strip()
        if not config["url"]:
            raise HTTPException(
                status_code=400,
                detail="Outgoing webhook requires a non-empty 'url' string in config",
            )
        _validate_literal_webhook_url(config["url"])

        # HTTP method validation
        method = config.get("method", "POST")
        if not isinstance(method, str):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'method' must be a string ('POST' or 'PUT')",
            )
        method = method.upper()
        if method not in ("POST", "PUT"):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'method' must be 'POST' or 'PUT'",
            )
        # Normalize method to uppercase in config
        config["method"] = method

        # Payload template must be a string if present
        payload_template = config.get("payload_template")
        if payload_template is not None and not isinstance(payload_template, str):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'payload_template' must be a string",
            )

        # Headers must be a dict of string→string if present
        headers = config.get("headers")
        if headers is not None:
            if not isinstance(headers, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Webhook 'headers' must be an object of key-value strings",
                )
            for k, v in headers.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raise HTTPException(
                        status_code=400,
                        detail="Webhook 'headers' keys and values must be strings",
                    )
                if not _HTTP_HEADER_TOKEN_PATTERN.fullmatch(k):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Webhook 'headers' contains invalid header name "
                            f"'{k}'. Header names must match RFC 7230 token format"
                        ),
                    )

        # Timeout validation
        timeout = config.get("timeout_seconds")
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
            or timeout > 300
        ):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'timeout_seconds' must be a number between 1 and 300",
            )

        # Auth type validation
        auth_type = config.get("auth_type", "none")
        if auth_type not in ("none", "bearer", "basic", "custom_header"):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'auth_type' must be 'none', 'bearer', 'basic', or 'custom_header'",
            )

        # Validate secret refs for auth fields
        _webhook_ref_keys = []
        if auth_type == "bearer":
            _webhook_ref_keys.append("auth_token_ref")
        elif auth_type == "basic":
            _webhook_ref_keys.append("auth_password_ref")
            auth_username = config.get("auth_username")
            if not isinstance(auth_username, str) or not auth_username.strip():
                raise HTTPException(
                    status_code=400,
                    detail="Webhook 'auth_username' is required and must be non-empty when auth_type is 'basic'",
                )
        elif auth_type == "custom_header":
            _webhook_ref_keys.append("auth_header_value_ref")
            # Custom header name is required and must be a valid HTTP header name
            header_name = config.get("auth_header_name")
            if (
                not isinstance(header_name, str)
                or not header_name
                or not _HTTP_HEADER_TOKEN_PATTERN.fullmatch(header_name)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Webhook 'auth_header_name' is required when auth_type is 'custom_header' "
                        "and must match RFC 7230 token format"
                    ),
                )

        # Signing policy (optional)
        signing = config.get("signing")
        if signing is not None:
            if not isinstance(signing, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'signing' field: expected object",
                )
            _validate_signing_policy(signing)

        for key in _webhook_ref_keys:
            value = config.get(key)
            if not value or not isinstance(value, str):
                raise HTTPException(
                    status_code=400,
                    detail=f"Webhook '{key}' is required and must be a non-empty string",
                )
        # TLS verification defaults to true
        verify_tls = config.get("verify_tls", True)
        if not isinstance(verify_tls, bool):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'verify_tls' must be a boolean",
            )

        # Custom CA bundle validation (PEM format)
        ca_bundle = config.get("custom_ca_bundle")
        if ca_bundle is not None:
            problem = certificate_bundle_problem(ca_bundle)
            if problem is not None:
                raise HTTPException(status_code=400, detail=f"Webhook 'custom_ca_bundle' {problem}")

        # Retry config validation
        retry_count = config.get("retry_count")
        if retry_count is not None and (
            isinstance(retry_count, bool)
            or not isinstance(retry_count, int)
            or retry_count < 0
            or retry_count > 10
        ):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'retry_count' must be an integer between 0 and 10",
            )
        retry_backoff = config.get("retry_backoff_seconds")
        if retry_backoff is not None and (
            isinstance(retry_backoff, bool)
            or not isinstance(retry_backoff, (int, float))
            or retry_backoff < 0
            or retry_backoff > 60
        ):
            raise HTTPException(
                status_code=400,
                detail="Webhook 'retry_backoff_seconds' must be a number between 0 and 60",
            )


def _redacted_config(destination: NotificationDestinationModel) -> dict:
    """Return the destination's config with plaintext credential values redacted.

    Credential fields accept references only, but a config saved earlier may
    still hold a literal value; it keeps working when notifications are sent
    and is never returned or written to an audit snapshot.
    """
    config, redacted = redact_destination_config(destination.type, destination.config_json)
    if redacted:
        logger.warning(
            "Notification destination credential fields hold plaintext values; they are "
            "redacted. Store them as secrets, reference them with {{ secret('…') }} and "
            "rotate them.",
            extra={"destination_id": str(destination.id), "fields": redacted},
        )
    return config


def _audit_snapshot(destination: NotificationDestinationModel) -> dict:
    """Audit snapshot of ``destination`` with credential values redacted."""
    snapshot = entity_to_dict(destination, NOTIFICATION_DEST_AUDIT_FIELDS)
    snapshot["config_json"] = _redacted_config(destination)
    return snapshot


def _destination_to_read(destination: NotificationDestinationModel) -> NotificationDestination:
    """Build the read model with a redacted config."""
    response = NotificationDestination.model_validate(destination)
    response.config_json = _redacted_config(destination)
    response.shared = is_shared_org_row(destination)
    return response


# ============================================================
# Destinations CRUD
# ============================================================


@router.post(
    "/destinations",
    response_model=NotificationDestination,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_destination(
    request: NotificationDestinationCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> NotificationDestination:
    """Create a new notification destination."""
    # Type validation is now handled by Pydantic schema (NotificationDestinationType enum)

    # Check for duplicate name (excluding soft-deleted)
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.name == request.name,
            NotificationDestinationModel.deleted_at.is_(None),
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Destination with this name already exists")

    # Validate config based on type
    _validate_destination_config(request.type, request.config_json)

    destination = NotificationDestinationModel(
        id=uuid4(),
        name=request.name,
        type=request.type,
        enabled=request.enabled,
        config_json=request.config_json,
        created_at=datetime.now(UTC),
    )
    db.add(destination)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=_audit_snapshot(destination),
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "uq_notification_destinations_name" in str(exc):
            raise HTTPException(
                status_code=409, detail="Destination with this name already exists"
            ) from None
        raise
    await db.refresh(destination)

    logger.info(
        json.dumps(
            {
                "action": "create_notification_destination",
                "destination_id": str(destination.id),
                "name": destination.name,
                "type": destination.type,
            }
        )
    )

    return _destination_to_read(destination)


@router.get(
    "/destinations",
    response_model=list[NotificationDestinationListItem],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_destinations(
    include_deleted: bool = False,
    db: AsyncSession = Depends(get_db),
) -> list[NotificationDestinationListItem]:
    """List all notification destinations.

    By default, soft-deleted destinations are hidden.
    Use include_deleted=true to include deleted destinations.
    """
    query = select(NotificationDestinationModel).order_by(NotificationDestinationModel.name)

    if not include_deleted:
        query = query.where(NotificationDestinationModel.deleted_at.is_(None))

    result = await db.execute(query)
    destinations = result.scalars().all()
    items = []
    for d in destinations:
        item = NotificationDestinationListItem.model_validate(d)
        item.config_json = _redacted_config(d)
        item.shared = is_shared_org_row(d)
        items.append(item)
    return items


@router.get(
    "/destinations/{destination_id}",
    response_model=NotificationDestination,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_destination(
    destination_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> NotificationDestination:
    """Get a notification destination by ID."""
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Destination not found")
    return _destination_to_read(destination)


@router.patch(
    "/destinations/{destination_id}",
    response_model=NotificationDestination,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_destination(
    destination_id: UUID,
    request: NotificationDestinationUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> NotificationDestination:
    """Update a notification destination."""
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id,
            NotificationDestinationModel.deleted_at.is_(None),
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Destination not found")

    # Capture before state for audit
    before_state = _audit_snapshot(destination)

    # Check for duplicate name if name is being changed (excluding soft-deleted)
    if request.name is not None and request.name != destination.name:
        existing = await db.execute(
            select(NotificationDestinationModel).where(
                NotificationDestinationModel.name == request.name,
                NotificationDestinationModel.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Destination with this name already exists")

    # If config_json is being updated, validate it
    if request.config_json is not None:
        _validate_destination_config(destination.type, request.config_json)

    # Update fields that were provided
    update_data = request.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(destination, field, value)

    destination.updated_at = datetime.now(UTC)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=_audit_snapshot(destination),
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "uq_notification_destinations_name" in str(exc):
            raise HTTPException(
                status_code=409, detail="Destination with this name already exists"
            ) from None
        raise
    await db.refresh(destination)

    logger.info(
        json.dumps(
            {
                "action": "update_notification_destination",
                "destination_id": str(destination.id),
                "name": destination.name,
            }
        )
    )

    return _destination_to_read(destination)


@router.delete(
    "/destinations/{destination_id}",
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_destination(
    destination_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Soft delete a notification destination."""
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id,
            NotificationDestinationModel.deleted_at.is_(None),
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Destination not found")

    # Capture before state for audit
    before_state = _audit_snapshot(destination)

    destination.deleted_at = datetime.now(UTC)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "delete_notification_destination",
                "destination_id": str(destination.id),
                "name": destination.name,
            }
        )
    )

    return {"status": "deleted", "id": str(destination_id)}


@router.post(
    "/destinations/{destination_id}/restore",
    response_model=NotificationDestination,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_destination(
    destination_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> NotificationDestination:
    """Restore a soft-deleted notification destination."""
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id,
            NotificationDestinationModel.deleted_at.isnot(None),
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Deleted destination not found")

    # Check for name conflict with existing active destinations
    existing = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.name == destination.name,
            NotificationDestinationModel.deleted_at.is_(None),
            NotificationDestinationModel.id != destination_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="A destination with this name already exists. Rename it before restoring.",
        )

    # Capture before state for audit
    before_state = _audit_snapshot(destination)

    destination.deleted_at = None

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=_audit_snapshot(destination),
    )

    await db.commit()
    await db.refresh(destination)

    logger.info(
        json.dumps(
            {
                "action": "restore_notification_destination",
                "destination_id": str(destination.id),
                "name": destination.name,
            }
        )
    )

    return _destination_to_read(destination)


@router.delete(
    "/destinations/{destination_id}/permanent",
    responses=AUTH_ERROR_RESPONSES,
)
async def permanent_delete_destination(
    destination_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Permanently delete a notification destination.

    Only soft-deleted destinations can be permanently deleted.
    Associated subscriptions will be cascade deleted.
    """
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id,
            NotificationDestinationModel.deleted_at.isnot(None),
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Deleted destination not found")

    # Capture before state for audit
    before_state = _audit_snapshot(destination)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(destination)
    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "permanent_delete_notification_destination",
                "destination_id": str(destination.id),
                "name": destination.name,
            }
        )
    )

    return {"status": "permanently_deleted", "id": str(destination_id)}


@router.post(
    "/destinations/{destination_id}/duplicate",
    response_model=NotificationDestination,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def duplicate_destination(
    destination_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> NotificationDestination:
    """Duplicate a notification destination."""
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id,
            NotificationDestinationModel.deleted_at.is_(None),
        )
    )
    source = result.scalar_one_or_none()
    if not source:
        raise HTTPException(status_code=404, detail="Destination not found")

    # Generate unique name
    base_name = f"{source.name} (copy)"
    new_name = base_name
    counter = 1
    max_attempts = 1000
    while counter <= max_attempts:
        existing = await db.execute(
            select(NotificationDestinationModel).where(
                NotificationDestinationModel.name == new_name,
                NotificationDestinationModel.deleted_at.is_(None),
            )
        )
        if not existing.scalar_one_or_none():
            break
        counter += 1
        new_name = f"{base_name} {counter}"
    else:
        raise HTTPException(
            status_code=400,
            detail="Unable to generate unique name after 1000 attempts",
        )

    destination = NotificationDestinationModel(
        id=uuid4(),
        name=new_name,
        type=source.type,
        enabled=source.enabled,
        config_json=source.config_json.copy() if source.config_json else {},
        created_at=datetime.now(UTC),
    )
    db.add(destination)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="duplicate",
        outcome="success",
        resource_type="notification_destination",
        resource_id=str(destination.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=_audit_snapshot(destination),
        extra_details={"source_id": str(source.id)},
    )

    await db.commit()
    await db.refresh(destination)

    logger.info(
        json.dumps(
            {
                "action": "duplicate_notification_destination",
                "source_id": str(source.id),
                "destination_id": str(destination.id),
                "name": destination.name,
            }
        )
    )

    return _destination_to_read(destination)


# ============================================================
# Test Destination
# ============================================================


@router.post(
    "/destinations/test-config",
    response_model=NotificationTestResult,
    responses=AUTH_ERROR_RESPONSES,
)
async def test_destination_config(
    request: NotificationDestinationCreate,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> NotificationTestResult:
    """Test a notification destination configuration without saving it.

    This allows testing configuration before creating the destination.
    Returns {ok: true} on success, {ok: false, error: "..."} on failure.
    The test notification is dispatched through the worker via Temporal.
    """
    # Validate config based on type
    _validate_destination_config(request.type, request.config_json)

    from ..services.notifications import notification_org_scope, test_notification_via_worker

    # Resolve vars/secret() in the org the destination is being created in.
    org_slug, shared_org_slug = await notification_org_scope(db, org.org_id)
    try:
        result = await test_notification_via_worker(
            destination_type=request.type,
            destination_name=request.name,
            destination_config=request.config_json,
            org_id=org.org_id,
            org_slug=org_slug,
            shared_org_slug=shared_org_slug,
        )
        if result.get("failed", 0) > 0:
            error = result["failures"][0]["error"] if result.get("failures") else "Unknown error"
            logger.warning(
                json.dumps(
                    {
                        "action": "test_notification_config",
                        "name": request.name,
                        "type": request.type,
                        "result": "failure",
                        "error": error,
                    }
                )
            )
            return NotificationTestResult(ok=False, error=error)

        logger.info(
            json.dumps(
                {
                    "action": "test_notification_config",
                    "name": request.name,
                    "type": request.type,
                    "result": "success",
                }
            )
        )
        return NotificationTestResult(ok=True)
    except Exception as e:
        logger.warning(
            json.dumps(
                {
                    "action": "test_notification_config",
                    "name": request.name,
                    "type": request.type,
                    "result": "failure",
                    "error": str(e),
                }
            )
        )
        return NotificationTestResult(ok=False, error=str(e))


@router.post(
    "/destinations/{destination_id}/test",
    response_model=NotificationTestResult,
    responses=AUTH_ERROR_RESPONSES,
)
async def test_destination(
    destination_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> NotificationTestResult:
    """Test a notification destination by sending a test message.

    Returns {ok: true} on success, {ok: false, error: "..."} on failure.
    This endpoint validates configuration and attempts to send a test notification.
    """
    result = await db.execute(
        select(NotificationDestinationModel).where(
            NotificationDestinationModel.id == destination_id
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Destination not found")

    from ..services.notifications import notification_org_scope, test_notification_via_worker

    actor_sub, actor_username = get_actor_info(principal)
    # Resolve vars/secret() in the destination's own org. A run uses the run's org
    # and flow instead, so a test can resolve differently (see the notifications doc).
    org_slug, shared_org_slug = await notification_org_scope(
        db, destination.org_id, destination_ids=[destination.id]
    )

    dest_type: str = str(
        destination.type.value if hasattr(destination.type, "value") else destination.type
    )

    try:
        wf_result = await test_notification_via_worker(
            destination_type=dest_type,
            destination_name=destination.name,
            destination_config=destination.config_json,
            org_id=destination.org_id,
            org_slug=org_slug,
            shared_org_slug=shared_org_slug,
        )

        if wf_result.get("failed", 0) > 0:
            failures = wf_result.get("failures", [])
            error = failures[0]["error"] if failures else "Unknown error"
            # Log as warning - this is a known failure, not an exception
            logger.warning(
                json.dumps(
                    {
                        "action": "test_notification_destination",
                        "destination_id": str(destination.id),
                        "result": "workflow_failure",
                        "error": error,
                    }
                )
            )
            # Emit audit log for workflow-reported failure
            await emit_audit_log(
                db=db,
                event_type="notification.tested",
                action="test",
                outcome="failure",
                resource_type="notification_destination",
                resource_id=str(destination.id),
                actor_sub=actor_sub,
                actor_username=actor_username,
                after_state={
                    "destination_id": str(destination.id),
                    "name": destination.name,
                    "type": dest_type,
                    "error": error,
                },
            )
            await db.commit()
            return NotificationTestResult(ok=False, error=error)

        logger.info(
            json.dumps(
                {
                    "action": "test_notification_destination",
                    "destination_id": str(destination.id),
                    "result": "success",
                }
            )
        )

        # Emit audit log for successful test
        await emit_audit_log(
            db=db,
            event_type="notification.tested",
            action="test",
            outcome="success",
            resource_type="notification_destination",
            resource_id=str(destination.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            after_state={
                "destination_id": str(destination.id),
                "name": destination.name,
                "type": dest_type,
            },
        )
        await db.commit()

        return NotificationTestResult(ok=True)
    except Exception as e:
        logger.warning(
            json.dumps(
                {
                    "action": "test_notification_destination",
                    "destination_id": str(destination.id),
                    "result": "failure",
                    "error": str(e),
                }
            )
        )

        # Emit audit log for failed test
        await emit_audit_log(
            db=db,
            event_type="notification.tested",
            action="test",
            outcome="failure",
            resource_type="notification_destination",
            resource_id=str(destination.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            after_state={
                "destination_id": str(destination.id),
                "name": destination.name,
                "type": dest_type,
                "error": str(e),
            },
        )
        await db.commit()

        return NotificationTestResult(ok=False, error=str(e))
