# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit stream sinks: where the platform pushes its audit log.

Platform-wide and platform-admin-only (``audit_sink:*``; ``/settings`` is
platform-scoped). The dispatcher (``apps/api/services/audit_stream``) does the
sending; these routes configure sinks, show how delivery is going and run a
sink type's connection test. A config holds secret references only.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from hegemony_audit_sink_sdk import AuditSinkContext, DeliveryError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core import get_settings
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType, AuditSinkStatus

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..models import AuditSink
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    AuditSinkCreate,
    AuditSinkRead,
    AuditSinkTestResponse,
    AuditSinkTypeRead,
    AuditSinkUpdate,
)
from ..services.audit_sequence import (
    SEQUENCE_BATCH_SIZE,
    highest_audit_seq,
    lock_audit_sequence,
    sequence_all_audit_entries,
)
from ..services.audit_stream import registry
from ..services.audit_stream.config import sink_config_errors, writable_formats
from ..services.audit_stream.services import PlatformSinkServices

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings/audit-sinks", tags=["audit"])

AUDIT_SINK_AUDIT_FIELDS = ["name", "sink_type", "event_format", "config", "enabled"]

#: Upper bound in seconds for a connection test.
CHECK_TIMEOUT_SECONDS = 15.0


def _read(sink: AuditSink, highest: int) -> AuditSinkRead:
    read = AuditSinkRead.model_validate(sink)
    read.pending = max(0, highest - sink.delivered_seq)
    return read


async def _get(db: AsyncSession, sink_id: UUID) -> AuditSink:
    sink = (await db.execute(select(AuditSink).where(AuditSink.id == sink_id))).scalar_one_or_none()
    if sink is None:
        raise HTTPException(status_code=404, detail="Audit sink not found")
    return sink


async def _ensure_name_free(db: AsyncSession, name: str, *, own_id: UUID | None = None) -> None:
    statement = select(AuditSink.id).where(AuditSink.name == name)
    if own_id is not None:
        statement = statement.where(AuditSink.id != own_id)
    if (await db.execute(statement)).first() is not None:
        raise HTTPException(status_code=409, detail=f"An audit sink named '{name}' already exists")


def _check(sink_type: str, event_format: str, config: dict[str, Any]) -> None:
    errors = sink_config_errors(sink_type, event_format, config)
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))


@router.get("/types", response_model=list[AuditSinkTypeRead], responses=AUTH_ERROR_RESPONSES)
async def list_audit_sink_types() -> list[AuditSinkTypeRead]:
    """List the sink types the installed plugins provide, presets included."""
    types: list[AuditSinkTypeRead] = []
    for info in registry.list_sink_types():
        transport = registry.transport_of(info)
        types.append(
            AuditSinkTypeRead(
                sink_type=info.sink_type,
                display_name=info.display_name,
                description=info.description,
                config_schema=info.config_schema,
                formats=writable_formats(info),
                base_sink_type=info.base_sink_type,
                can_check=transport is not None and transport.check is not None,
            )
        )
    return types


@router.get("", response_model=list[AuditSinkRead], responses=AUTH_ERROR_RESPONSES)
async def list_audit_sinks(db: AsyncSession = Depends(get_db)) -> list[AuditSinkRead]:
    """List the audit stream sinks with their delivery state, by name."""
    highest = await highest_audit_seq(db)
    sinks = (await db.execute(select(AuditSink).order_by(AuditSink.name))).scalars().all()
    return [_read(sink, highest) for sink in sinks]


@router.get("/{sink_id}", response_model=AuditSinkRead, responses=AUTH_ERROR_RESPONSES)
async def get_audit_sink(sink_id: UUID, db: AsyncSession = Depends(get_db)) -> AuditSinkRead:
    """Get one audit stream sink with its delivery state."""
    return _read(await _get(db, sink_id), await highest_audit_seq(db))


@router.post("", response_model=AuditSinkRead, status_code=201, responses=AUTH_ERROR_RESPONSES)
async def create_audit_sink(
    request: AuditSinkCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> AuditSinkRead:
    """Add a sink. ``start_from`` picks whether it first receives the log already held."""
    _check(request.sink_type, request.event_format, request.config)
    await _ensure_name_free(db, request.name)
    # Waits for a retention pass in progress, which then cannot miss this sink.
    await lock_audit_sequence(db)
    if request.start_from == "now":
        # Entries committed but not numbered yet are part of the log already held:
        # number them first, so "now" starts after them, not before.
        await sequence_all_audit_entries(db, batch_size=SEQUENCE_BATCH_SIZE)
    highest = await highest_audit_seq(db)
    actor_sub, actor_username = get_actor_info(principal)
    sink = AuditSink(
        name=request.name,
        sink_type=request.sink_type,
        event_format=request.event_format,
        config=request.config,
        enabled=request.enabled,
        delivered_seq=highest if request.start_from == "now" else 0,
        status=AuditSinkStatus.HEALTHY.value,
        consecutive_failures=0,
        created_by=actor_username or actor_sub,
        created_at=datetime.now(UTC),
    )
    db.add(sink)
    await db.flush()
    await emit_audit_log(
        db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.AUDIT_SINK,
        resource_id=str(sink.id),
        resource_name=sink.name,
        org_id=None,
        after_state=entity_to_dict(sink, AUDIT_SINK_AUDIT_FIELDS),
        extra_details={"start_from": request.start_from, "delivered_seq": sink.delivered_seq},
    )
    await db.commit()
    await db.refresh(sink)
    logger.info("Audit sink created: name=%s type=%s", sink.name, sink.sink_type)
    return _read(sink, highest)


@router.patch("/{sink_id}", response_model=AuditSinkRead, responses=AUTH_ERROR_RESPONSES)
async def update_audit_sink(
    sink_id: UUID,
    request: AuditSinkUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> AuditSinkRead:
    """Change a sink. Any change makes a retrying or failing sink due again at once.

    Turning a sink off is always allowed, even when its plugin is gone, so an
    administrator can stop retention holding entries for it without deleting it.
    """
    sink = await _get(db, sink_id)
    before = entity_to_dict(sink, AUDIT_SINK_AUDIT_FIELDS)
    changes = request.model_dump(exclude_unset=True)
    if changes.get("name") is not None and changes["name"] != sink.name:
        await _ensure_name_free(db, changes["name"], own_id=sink.id)
    # `is not None`, not `or`: an empty format must be checked, not swapped for the old one.
    event_format = (
        changes["event_format"] if changes.get("event_format") is not None else sink.event_format
    )
    config = changes["config"] if changes.get("config") is not None else sink.config
    given = {field for field, value in changes.items() if value is not None}
    if not (given == {"enabled"} and changes["enabled"] is False):
        _check(sink.sink_type, event_format, config)
    if changes.get("enabled") is True and not sink.enabled:
        # Enabling lowers the checkpoint retention keeps entries for: wait for a
        # retention pass in progress, as adding a sink does.
        await lock_audit_sequence(db)
    for field in ("name", "event_format", "config", "enabled"):
        if changes.get(field) is not None:
            setattr(sink, field, changes[field])
    sink.status = AuditSinkStatus.HEALTHY.value
    sink.consecutive_failures = 0
    sink.next_attempt_at = None
    sink.revision += 1  # an outcome of a send started before this change is dropped
    sink.updated_at = datetime.now(UTC)
    after = entity_to_dict(sink, AUDIT_SINK_AUDIT_FIELDS)
    await emit_audit_log(
        db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.AUDIT_SINK,
        resource_id=str(sink.id),
        resource_name=sink.name,
        org_id=None,
        before_state=before,
        after_state=after,
    )
    await db.commit()
    await db.refresh(sink)
    return _read(sink, await highest_audit_seq(db))


@router.delete("/{sink_id}", status_code=204, responses=AUTH_ERROR_RESPONSES)
async def delete_audit_sink(
    sink_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a sink. Retention no longer keeps entries for it."""
    sink = await _get(db, sink_id)
    before = entity_to_dict(sink, AUDIT_SINK_AUDIT_FIELDS)
    await emit_audit_log(
        db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.AUDIT_SINK,
        resource_id=str(sink.id),
        resource_name=sink.name,
        org_id=None,
        before_state=before,
        extra_details={"delivered_seq": sink.delivered_seq},
    )
    await db.delete(sink)
    await db.commit()


@router.post(
    "/{sink_id}/test", response_model=AuditSinkTestResponse, responses=AUTH_ERROR_RESPONSES
)
async def test_audit_sink(
    sink_id: UUID, db: AsyncSession = Depends(get_db)
) -> AuditSinkTestResponse:
    """Run the sink type's connection test against the saved config.

    Sends no audit events and changes nothing. The outcome always comes back
    with HTTP 200 (``success`` and ``message``); only an unknown sink is a 404.
    """
    sink = await _get(db, sink_id)
    try:
        resolved = registry.resolve(sink.sink_type, dict(sink.config or {}))
    except registry.SinkTypeNotInstalled as exc:
        return AuditSinkTestResponse(success=False, message=str(exc))
    except ValueError as exc:
        return AuditSinkTestResponse(success=False, message=f"Configuration refused: {exc}")
    except Exception as exc:
        return AuditSinkTestResponse(
            success=False, message=f"Unexpected {type(exc).__name__} from the sink type"
        )
    check = resolved.transport.check
    if check is None:
        return AuditSinkTestResponse(
            success=False, message=f"Sink type '{sink.sink_type}' has no connection test"
        )
    context = AuditSinkContext(
        sink_id=str(sink.id),
        instance_id=get_settings().audit_stream_instance_id,
        config=resolved.config,
        services=PlatformSinkServices(async_sessionmaker(bind=db.bind, expire_on_commit=False)),
    )
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            await check(context)
    except TimeoutError:
        return AuditSinkTestResponse(
            success=False, message=f"No answer within {CHECK_TIMEOUT_SECONDS:g} seconds"
        )
    except Exception as exc:
        logger.info("Audit sink %s connection test failed: %s", sink.name, type(exc).__name__)
        # A sink's own errors, refused destinations, TLS and socket errors say
        # what went wrong without echoing a credential; anything else shows its
        # type only, as the dispatcher records it.
        if isinstance(exc, (DeliveryError, PermissionError, OSError, ValueError)):
            return AuditSinkTestResponse(success=False, message=f"{type(exc).__name__}: {exc}")
        return AuditSinkTestResponse(
            success=False, message=f"Unexpected {type(exc).__name__} from the sink"
        )
    return AuditSinkTestResponse(success=True)
