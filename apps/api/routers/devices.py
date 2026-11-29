# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device management endpoints."""

import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import MaintenanceState

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Device as DeviceModel, Site as SiteModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    BulkResourceActionRequest,
    BulkResourceActionResponse,
    BulkResourceActionResult,
    ConflictDetail,
    Device,
    DeviceCreate,
    DeviceListResponse,
    DeviceOverlayUpdate,
    DeviceSelectionResponse,
    DeviceUpdate,
    ErrorDetail,
)
from ..services.inventory.materialization import (
    DEVICE_UPSERT_UNTOUCHED_COLUMNS,
    apply_maintenance_state_override,
)
from ..services.inventory.tags import effective_tag_value, effective_tags
from ..services.tag_filters import extract_tag_filters
from ..tenancy_orm import org_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/devices", tags=["devices"])

# Fields to include in audit log snapshots
DEVICE_AUDIT_FIELDS = [
    "id",
    "name",
    "hostname",
    "mgmt_host",
    "mgmt_port",
    "platform",
    "attributes",
    "site_id",
    "provider_id",
    "external_id",
    "display_name",
    "access_config",
    "tags_local",
    "tags",
    "maintenance_state_override",
]

#: The columns the overlay route may write, and nothing else. All three are in
#: DEVICE_UPSERT_UNTOUCHED_COLUMNS: a provider sync never writes them, which is
#: what lets an operator's note survive the next sync.
DEVICE_OVERLAY_COLUMNS = frozenset(
    {"tags_local", "maintenance_state", "maintenance_state_override"}
)
assert DEVICE_OVERLAY_COLUMNS <= DEVICE_UPSERT_UNTOUCHED_COLUMNS

DEVICE_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_ERROR_RESPONSES,
    409: {
        "description": "Device is externally managed and cannot be mutated locally",
        "model": ConflictDetail,
    },
}

DEVICE_SEARCH_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_ERROR_RESPONSES,
    422: {
        "description": "Invalid tag filter query parameter",
        "model": ErrorDetail,
    },
}

DEVICE_SEARCH_SELECT_ALL_LIMIT = 10_000

DEVICE_SORT_COLUMNS = {
    "name": DeviceModel.name,
    "hostname": DeviceModel.hostname,
    "mgmt_host": DeviceModel.mgmt_host,
    "platform": DeviceModel.platform,
    "vendor": DeviceModel.attributes["vendor"].as_string(),
    "provider_id": DeviceModel.provider_id,
    "created_at": DeviceModel.created_at,
    "updated_at": DeviceModel.updated_at,
}

TAG_FILTER_QUERY = Query(
    description=(
        "Canonical tag filters as an object (deepObject style, e.g. "
        "tags[role]=core). Legacy tag.<key>=<value> parameters are also accepted. "
        "A filter matches the device's effective tags: the provider's tags with the "
        "local overlay (tags_local) applied key by key, so where both name a key the "
        "local value is the one that matches."
    ),
    json_schema_extra={"$ref": "#/components/schemas/TagFilters"},
)


def _is_external_device(device: DeviceModel) -> bool:
    """Return True when the device identity is owned by an external provider."""
    return (getattr(device, "provider_id", "local") or "local") != "local"


def _raise_external_device_read_only() -> None:
    """Reject local mutations against provider-sourced device rows."""
    raise HTTPException(
        status_code=409,
        detail=(
            "External provider-sourced devices are read-only. Update the inventory provider "
            "source of truth, or duplicate the device to create a local copy."
        ),
    )


def _exception_detail_to_text(detail: object) -> str:
    """Convert HTTPException detail payloads into compact per-item messages."""
    if isinstance(detail, str):
        return detail
    try:
        return json.dumps(detail)
    except TypeError:
        return str(detail)


def _bulk_error_result(
    device_id: UUID,
    exc: HTTPException,
    *,
    name: str | None = None,
) -> BulkResourceActionResult:
    """Build a failed bulk-result row from an HTTPException."""
    return BulkResourceActionResult(
        id=device_id,
        name=name,
        status="error",
        status_code=exc.status_code,
        detail=_exception_detail_to_text(exc.detail),
    )


async def _ensure_site_in_org_or_404(db: AsyncSession, site_id: UUID, org) -> None:
    """Reject a device's site_id that points to another org's site (cross-org ref -> 404)."""
    result = await db.execute(
        select(SiteModel.id).where(SiteModel.id == site_id, org_filter(SiteModel, org))
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Site not found")


async def _get_device_or_404(db: AsyncSession, device_id: UUID) -> DeviceModel:
    """Load a device or raise the existing not-found shape."""
    result = await db.execute(select(DeviceModel).where(DeviceModel.id == device_id))
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


async def _collect_descendant_site_ids(db: AsyncSession, root_site_id: UUID) -> set[UUID]:
    """Collect a site and all active descendant site IDs."""
    site_ids = {root_site_id}
    frontier = {root_site_id}

    while frontier:
        result = await db.execute(
            select(SiteModel.id).where(
                SiteModel.parent_id.in_(frontier),
                SiteModel.deleted_at.is_(None),
            )
        )
        children = set(result.scalars().all()) - site_ids
        if not children:
            break
        site_ids.update(children)
        frontier = children

    return site_ids


async def _build_device_search_query(
    db: AsyncSession,
    request: Request,
    *,
    tags: object | None = None,
    include_deleted: bool,
    q: str | None,
    site_id: UUID | None,
    include_site_descendants: bool,
    provider_id: str | None,
    platform: str | None,
    vendor: str | None,
    maintenance_state: str | None = None,
    sync_status: str | None = None,
) -> Select[tuple[DeviceModel]]:
    """Build the filtered device search query shared by page and select-all endpoints."""
    filters = [] if include_deleted else [DeviceModel.deleted_at.is_(None)]
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"

    query_text = q.strip() if isinstance(q, str) and q.strip() else None
    if query_text:
        pattern = f"%{query_text}%"
        filters.append(
            or_(
                DeviceModel.name.ilike(pattern),
                DeviceModel.display_name.ilike(pattern),
                DeviceModel.hostname.ilike(pattern),
                DeviceModel.mgmt_host.ilike(pattern),
            )
        )

    if site_id:
        if include_site_descendants:
            filters.append(DeviceModel.site_id.in_(await _collect_descendant_site_ids(db, site_id)))
        else:
            filters.append(DeviceModel.site_id == site_id)

    provider_value = (
        provider_id.strip() if isinstance(provider_id, str) and provider_id.strip() else None
    )
    if provider_value:
        filters.append(DeviceModel.provider_id == provider_value)

    platform_value = platform.strip() if isinstance(platform, str) and platform.strip() else None
    if platform_value:
        filters.append(DeviceModel.platform.ilike(f"%{platform_value}%"))

    vendor_value = vendor.strip() if isinstance(vendor, str) and vendor.strip() else None
    if vendor_value:
        filters.append(DeviceModel.attributes["vendor"].as_string().ilike(f"%{vendor_value}%"))

    state_value = (
        maintenance_state.strip().lower()
        if isinstance(maintenance_state, str) and maintenance_state.strip()
        else None
    )
    if state_value:
        filters.append(DeviceModel.maintenance_state == MaintenanceState(state_value))

    sync_value = (
        sync_status.strip().lower()
        if isinstance(sync_status, str) and sync_status.strip()
        else None
    )
    if sync_value:
        filters.append(DeviceModel.sync_status == sync_value)

    for tag_key, tag_value in extract_tag_filters(request, tags).items():
        filters.append(
            effective_tag_value(DeviceModel.tags, DeviceModel.tags_local, tag_key, dialect_name)
            == tag_value
        )

    query = select(DeviceModel)
    if filters:
        query = query.where(*filters)
    return query


def _apply_device_sort(
    query: Select[tuple[DeviceModel]],
    *,
    sort_by: str,
    sort_dir: Literal["asc", "desc"],
) -> Select[tuple[DeviceModel]]:
    """Apply stable sorting for device search results."""
    sort_column = DEVICE_SORT_COLUMNS.get(sort_by, DeviceModel.name)
    sort_expression = sort_column.desc() if sort_dir == "desc" else sort_column.asc()
    return query.order_by(sort_expression, DeviceModel.id.asc())


async def _soft_delete_device_record(
    device: DeviceModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Soft-delete a loaded device without committing the transaction."""
    if device.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Device not found")

    if _is_external_device(device):
        _raise_external_device_read_only()

    before_state = entity_to_dict(device, DEVICE_AUDIT_FIELDS)

    device.deleted_at = datetime.now(UTC)
    device.deleted_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )


async def _restore_device_record(
    device: DeviceModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Restore a loaded soft-deleted device without committing the transaction."""
    if device.deleted_at is None:
        raise HTTPException(status_code=400, detail="Device is not deleted")

    if _is_external_device(device):
        _raise_external_device_read_only()

    existing = await db.execute(
        select(DeviceModel).where(
            DeviceModel.name == device.name,
            DeviceModel.deleted_at.is_(None),
            DeviceModel.id != device.id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="A device with this name already exists. Rename it before restoring.",
        )

    device.deleted_at = None
    device.deleted_by = None
    device.updated_at = datetime.now(UTC)
    device.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(device, DEVICE_AUDIT_FIELDS),
        entity=device,
    )


async def _permanent_delete_device_record(
    device: DeviceModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Permanently delete a loaded soft-deleted device without committing."""
    if device.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Device must be soft-deleted first. Use DELETE /{id} to soft-delete.",
        )

    if _is_external_device(device):
        _raise_external_device_read_only()

    before_state = entity_to_dict(device, DEVICE_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(device)


async def _bulk_mutate_devices(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession,
    *,
    action_name: str,
    success_status: Literal["deleted", "restored", "permanently_deleted"],
) -> BulkResourceActionResponse:
    """Apply a device mutation to multiple IDs and collect per-record failures."""
    actor_sub, actor_username = get_actor_info(principal)
    result = await db.execute(select(DeviceModel).where(DeviceModel.id.in_(request.ids)))
    device_map = {device.id: device for device in result.scalars().all()}
    results: dict[UUID, BulkResourceActionResult] = {}
    succeeded = 0

    for device_id in request.ids:
        device = device_map.get(device_id)
        if device is None:
            results[device_id] = _bulk_error_result(
                device_id,
                HTTPException(status_code=404, detail="Device not found"),
            )
            continue

        try:
            if success_status == "deleted":
                await _soft_delete_device_record(device, db, actor_sub, actor_username)
            elif success_status == "restored":
                await _restore_device_record(device, db, actor_sub, actor_username)
            else:
                await _permanent_delete_device_record(device, db, actor_sub, actor_username)
        except HTTPException as exc:
            results[device_id] = _bulk_error_result(device_id, exc, name=device.name)
            continue

        succeeded += 1
        results[device_id] = BulkResourceActionResult(
            id=device_id,
            name=device.name,
            status=success_status,
            status_code=None,
            detail=None,
        )

    await db.commit()

    failed = len(request.ids) - succeeded
    logger.info(
        "bulk device action summary",
        extra={
            "action": action_name,
            "resource_type": "device",
            "requested": len(request.ids),
            "succeeded": succeeded,
            "failed": failed,
        },
    )

    return BulkResourceActionResponse(
        total=len(request.ids),
        succeeded=succeeded,
        failed=failed,
        results=[results[device_id] for device_id in request.ids],
    )


@router.post("", response_model=Device, responses=AUTH_ERROR_RESPONSES)
async def create_device(
    request: DeviceCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Create a new device in the inventory."""
    # A referenced site must live in the active org
    if request.site_id is not None:
        await _ensure_site_in_org_or_404(db, request.site_id, org)

    # Check for duplicate name (exclude soft-deleted)
    result = await db.execute(
        select(DeviceModel).where(
            DeviceModel.name == request.name,
            DeviceModel.deleted_at.is_(None),
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Device with this name already exists")

    actor_sub, actor_username = get_actor_info(principal)

    device = DeviceModel(
        id=uuid4(),
        name=request.name,
        attributes=request.attributes,
        hostname=request.hostname,
        mgmt_host=request.mgmt_host,
        mgmt_port=request.mgmt_port,
        mgmt_ips=request.mgmt_ips or [],
        platform=request.platform,
        site_id=request.site_id,
        provider_id="local",
        external_id=None,
        display_name=request.name,
        access_config=request.access_config or {},
        tags=request.tags or {},
        tags_local=request.tags or {},
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(device)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(device, DEVICE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(device)

    logger.info(
        json.dumps(
            {
                "action": "create_device",
                "device_id": str(device.id),
                "name": device.name,
                "mgmt_host": device.mgmt_host,
            }
        )
    )

    return Device.from_device(device)


@router.get("", response_model=list[Device], responses=AUTH_ERROR_RESPONSES)
async def list_devices(
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = False,
) -> list[Device]:
    """List all devices in inventory.

    By default, soft-deleted devices are hidden. Use include_deleted=true to include
    deleted devices in addition to active ones.
    """
    query = select(DeviceModel).order_by(DeviceModel.name)

    if not include_deleted:
        query = query.where(DeviceModel.deleted_at.is_(None))

    result = await db.execute(query)
    devices = result.scalars().all()
    return [Device.from_device(d) for d in devices]


@router.get("/search", response_model=DeviceListResponse, responses=DEVICE_SEARCH_RESPONSES)
async def search_devices(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    per_page: int = Query(50, ge=1, le=500, description="Items per page"),
    include_deleted: bool = Query(False, description="Include soft-deleted devices"),
    q: str | None = Query(None, description="Search name, display name, hostname, or mgmt host"),
    site_id: UUID | None = Query(None, description="Filter by site ID"),
    include_site_descendants: bool = Query(
        False,
        description="Include devices assigned to descendant sites when site_id is provided",
    ),
    provider_id: str | None = Query(None, description="Filter by inventory provider ID"),
    platform: str | None = Query(None, description="Filter by platform contains match"),
    vendor: str | None = Query(None, description="Filter by vendor contains match"),
    maintenance_state: Literal["active", "maintenance", "disabled"] | None = Query(
        None,
        description=(
            "Filter by maintenance state. Provider-sourced devices carry the source "
            "system's lifecycle state here (a NetBox device marked offline or "
            "decommissioning, for example)."
        ),
    ),
    sort_by: Literal[
        "name",
        "hostname",
        "mgmt_host",
        "platform",
        "vendor",
        "provider_id",
        "created_at",
        "updated_at",
    ] = Query("name", description="Sort column"),
    sort_dir: Literal["asc", "desc"] = Query("asc", description="Sort direction"),
    sync_status: Literal["active", "stale"] | None = Query(
        None,
        description=(
            "Filter by provider sync state: 'stale' is a device its provider stopped "
            "reporting (kept, never deleted); 'active' was seen in the latest sync."
        ),
    ),
    tags: Annotated[Any, TAG_FILTER_QUERY] = None,
) -> DeviceListResponse:
    """Search devices with server-side pagination and inventory filters.

    Tag filters use the typed ``tags`` object query parameter in deepObject form,
    for example ``/devices/search?tags[role]=core&tags[env]=prod``. Legacy
    ``tag.<key>=<value>`` parameters remain supported. A filter matches the
    device's effective tags (see :mod:`apps.api.services.inventory.tags`): the
    local overlay wins for the keys it names, the provider's tags fill the rest.
    """
    base_query = await _build_device_search_query(
        db,
        request,
        tags=tags,
        include_deleted=include_deleted,
        q=q,
        site_id=site_id,
        include_site_descendants=include_site_descendants,
        provider_id=provider_id,
        platform=platform,
        vendor=vendor,
        maintenance_state=maintenance_state,
        sync_status=sync_status,
    )

    total = (await db.execute(select(func.count()).select_from(base_query.subquery()))).scalar_one()
    total_pages = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    result = await db.execute(
        _apply_device_sort(base_query, sort_by=sort_by, sort_dir=sort_dir)
        .offset(offset)
        .limit(per_page)
    )
    devices = result.scalars().all()

    return DeviceListResponse(
        items=[Device.from_device(device) for device in devices],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get(
    "/search/ids",
    response_model=DeviceSelectionResponse,
    responses=DEVICE_SEARCH_RESPONSES,
)
async def select_matching_device_ids(
    request: Request,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = Query(False, description="Include soft-deleted devices"),
    q: str | None = Query(None, description="Search name, display name, hostname, or mgmt host"),
    site_id: UUID | None = Query(None, description="Filter by site ID"),
    include_site_descendants: bool = Query(
        False,
        description="Include devices assigned to descendant sites when site_id is provided",
    ),
    provider_id: str | None = Query(None, description="Filter by inventory provider ID"),
    platform: str | None = Query(None, description="Filter by platform contains match"),
    vendor: str | None = Query(None, description="Filter by vendor contains match"),
    maintenance_state: Literal["active", "maintenance", "disabled"] | None = Query(
        None,
        description=(
            "Filter by maintenance state. Provider-sourced devices carry the source "
            "system's lifecycle state here (a NetBox device marked offline or "
            "decommissioning, for example)."
        ),
    ),
    sync_status: Literal["active", "stale"] | None = Query(
        None,
        description=(
            "Filter by provider sync state: 'stale' is a device its provider stopped "
            "reporting (kept, never deleted); 'active' was seen in the latest sync."
        ),
    ),
    tags: Annotated[Any, TAG_FILTER_QUERY] = None,
    limit: int = Query(
        DEVICE_SEARCH_SELECT_ALL_LIMIT,
        ge=1,
        le=DEVICE_SEARCH_SELECT_ALL_LIMIT,
        description="Maximum device IDs to return",
    ),
) -> DeviceSelectionResponse:
    """Return device IDs matching search filters for select-all workflows."""
    base_query = await _build_device_search_query(
        db,
        request,
        tags=tags,
        include_deleted=include_deleted,
        q=q,
        site_id=site_id,
        include_site_descendants=include_site_descendants,
        provider_id=provider_id,
        platform=platform,
        vendor=vendor,
        maintenance_state=maintenance_state,
        sync_status=sync_status,
    )
    total = (await db.execute(select(func.count()).select_from(base_query.subquery()))).scalar_one()
    id_query = (
        _apply_device_sort(base_query, sort_by="name", sort_dir="asc")
        .with_only_columns(DeviceModel.id)
        .limit(limit)
    )
    ids = list((await db.execute(id_query)).scalars().all())
    return DeviceSelectionResponse(
        ids=ids,
        total=total,
        returned=len(ids),
        truncated=total > len(ids),
    )


@router.post(
    "/bulk/delete",
    response_model=BulkResourceActionResponse,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def bulk_delete_devices(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Soft-delete multiple devices with per-device success/failure results."""
    return await _bulk_mutate_devices(
        request,
        principal,
        db,
        action_name="bulk_soft_delete_devices",
        success_status="deleted",
    )


@router.post(
    "/bulk/restore",
    response_model=BulkResourceActionResponse,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def bulk_restore_devices(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Restore multiple soft-deleted devices with per-device results."""
    return await _bulk_mutate_devices(
        request,
        principal,
        db,
        action_name="bulk_restore_devices",
        success_status="restored",
    )


@router.post(
    "/bulk/permanent",
    response_model=BulkResourceActionResponse,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def bulk_permanent_delete_devices(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Permanently delete multiple soft-deleted devices with per-device results."""
    return await _bulk_mutate_devices(
        request,
        principal,
        db,
        action_name="bulk_permanent_delete_devices",
        success_status="permanently_deleted",
    )


@router.get(
    "/{device_id}",
    response_model=Device,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_device(
    device_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Get a device by ID."""
    result = await db.execute(select(DeviceModel).where(DeviceModel.id == device_id))
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return Device.from_device(device)


@router.put(
    "/{device_id}",
    response_model=Device,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def update_device(
    device_id: UUID,
    request: DeviceUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Update a device in the inventory."""
    if request.site_id is not None:
        await _ensure_site_in_org_or_404(db, request.site_id, org)
    result = await db.execute(
        select(DeviceModel).where(DeviceModel.id == device_id, org_filter(DeviceModel, org))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    # Don't allow updating soft-deleted devices
    if device.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Device not found")

    if _is_external_device(device):
        _raise_external_device_read_only()

    # Capture before state for audit
    before_state = entity_to_dict(device, DEVICE_AUDIT_FIELDS)

    # Check for duplicate name if name is being changed (exclude soft-deleted)
    if request.name is not None and request.name != device.name:
        existing = await db.execute(
            select(DeviceModel).where(
                DeviceModel.name == request.name,
                DeviceModel.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Device with this name already exists")

    actor_sub, actor_username = get_actor_info(principal)

    # Update fields that were provided
    update_data = request.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(device, field, value)
    if "tags" in update_data and "tags_local" not in update_data:
        device.tags_local = update_data["tags"] or {}
    if "name" in update_data:
        device.display_name = update_data["name"]

    device.updated_at = datetime.now(UTC)
    device.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(device, DEVICE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(device)
    result = await db.execute(select(DeviceModel).where(DeviceModel.id == device_id))
    device = result.scalar_one_or_none()
    assert device is not None, "Device disappeared after update"

    logger.info(
        json.dumps(
            {
                "action": "update_device",
                "device_id": str(device.id),
                "name": device.name,
                "updated_fields": list(update_data.keys()),
            }
        )
    )

    return Device.from_device(device)


@router.delete(
    "/{device_id}",
    status_code=204,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def delete_device(
    device_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a device from inventory.

    The device is marked as deleted but preserved in the database.
    Use the restore endpoint to recover, or permanent delete to remove completely.
    """
    actor_sub, actor_username = get_actor_info(principal)
    device = await _get_device_or_404(db, device_id)
    await _soft_delete_device_record(device, db, actor_sub, actor_username)

    await db.commit()

    logger.info(json.dumps({"action": "soft_delete_device", "device_id": str(device_id)}))


@router.post(
    "/{device_id}/restore",
    response_model=Device,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def restore_device(
    device_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Restore a soft-deleted device."""
    actor_sub, actor_username = get_actor_info(principal)
    device = await _get_device_or_404(db, device_id)
    await _restore_device_record(device, db, actor_sub, actor_username)

    await db.commit()
    await db.refresh(device)

    logger.info(json.dumps({"action": "restore_device", "device_id": str(device_id)}))

    return Device.from_device(device)


@router.delete(
    "/{device_id}/permanent",
    status_code=204,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def permanent_delete_device(
    device_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a device from inventory.

    This action is irreversible. Only works on soft-deleted devices.
    Admin role required.
    """
    actor_sub, actor_username = get_actor_info(principal)
    device = await _get_device_or_404(db, device_id)
    await _permanent_delete_device_record(device, db, actor_sub, actor_username)
    await db.commit()

    logger.info(json.dumps({"action": "permanent_delete_device", "device_id": str(device_id)}))


def _overlay_snapshot(device: DeviceModel) -> dict[str, Any]:
    """The audit snapshot of the overlay route: identity plus the columns it may write."""
    state = getattr(device, "maintenance_state", None)
    return {
        "id": str(device.id),
        "name": device.name,
        "provider_id": getattr(device, "provider_id", "local"),
        "external_id": getattr(device, "external_id", None),
        "tags_local": dict(getattr(device, "tags_local", None) or {}),
        "maintenance_state": getattr(state, "value", state),
        "maintenance_state_override": getattr(device, "maintenance_state_override", None),
    }


@router.patch(
    "/{device_id}/overlay",
    response_model=Device,
    responses=DEVICE_MUTATION_RESPONSES,
)
async def update_device_overlay(
    device_id: UUID,
    request: DeviceOverlayUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Set or clear the operator-owned overlay beside a device's provider data.

    The one write a provider-sourced device accepts. ``tags_local`` is the tag
    overlay (it wins over the provider's tags key by key and a sync never
    writes it); ``maintenance_state_override`` pins the lifecycle state
    locally, and clearing it puts the provider's last reported state back at
    once. Provider truth (name, addresses, the provider's tags) stays read-only;
    ``PUT`` on such a device still answers 409.

    On a local device only the override is accepted: its tags are its own and
    are edited with ``PUT``, so an overlay would give one map two writers.
    """
    result = await db.execute(
        select(DeviceModel).where(DeviceModel.id == device_id, org_filter(DeviceModel, org))
    )
    device = result.scalar_one_or_none()
    if not device or device.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Device not found")

    changes = request.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(
            status_code=422, detail="Send tags_local and/or maintenance_state_override"
        )
    if "tags_local" in changes and not _is_external_device(device):
        raise HTTPException(
            status_code=422,
            detail=(
                "tags_local is the overlay of a provider-sourced device; a local device's "
                "tags are edited with PUT /devices/{device_id}"
            ),
        )

    before_state = _overlay_snapshot(device)
    actor_sub, actor_username = get_actor_info(principal)

    if "tags_local" in changes:
        device.tags_local = dict(changes["tags_local"] or {})
    if "maintenance_state_override" in changes:
        apply_maintenance_state_override(device, changes["maintenance_state_override"])
    device.updated_at = datetime.now(UTC)
    device.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="annotate",
        outcome="success",
        resource_type="device",
        resource_id=str(device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=_overlay_snapshot(device),
    )

    await db.commit()
    await db.refresh(device)
    return Device.from_device(device)


@router.post(
    "/{device_id}/duplicate",
    response_model=Device,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def duplicate_device(
    device_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Device:
    """Duplicate a device.

    Creates a copy with name '<original> (copy)'.
    """
    result = await db.execute(select(DeviceModel).where(DeviceModel.id == device_id))
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    # Don't allow duplicating soft-deleted devices
    if device.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Device not found")

    actor_sub, actor_username = get_actor_info(principal)

    # Generate new name with (copy) suffix, ensure uniqueness (exclude soft-deleted)
    base_name = f"{device.name} (copy)"
    new_name = base_name
    counter = 1
    max_attempts = 100
    while counter <= max_attempts:
        existing = await db.execute(
            select(DeviceModel).where(
                DeviceModel.name == new_name,
                DeviceModel.deleted_at.is_(None),
            )
        )
        if not existing.scalar_one_or_none():
            break
        counter += 1
        new_name = f"{base_name} {counter}"
    else:
        raise HTTPException(
            status_code=400,
            detail="Unable to generate unique name after 100 attempts",
        )

    from ..services.inventory.device_data import device_inventory_data

    new_device = DeviceModel(
        id=uuid4(),
        name=new_name,
        attributes=device_inventory_data(device)["attributes"],
        hostname=device.hostname,
        mgmt_host=device.mgmt_host,
        mgmt_port=device.mgmt_port,
        mgmt_ips=device.mgmt_ips.copy() if device.mgmt_ips else [],
        platform=device.platform,
        site_id=device.site_id,
        provider_id="local",
        external_id=None,
        display_name=new_name,
        access_config=(getattr(device, "access_config", None) or {}).copy(),
        # A local copy starts from what the source device presents: the
        # provider's tags with the overlay applied. Both maps hold it, as on
        # every local device, so the copy has no overlay of its own to reconcile.
        tags=effective_tags(device.tags, getattr(device, "tags_local", None)),
        tags_local=effective_tags(device.tags, getattr(device, "tags_local", None)),
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(new_device)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="duplicate",
        outcome="success",
        resource_type="device",
        resource_id=str(new_device.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(new_device, DEVICE_AUDIT_FIELDS),
        extra_details={"source_id": str(device_id)},
    )

    await db.commit()
    await db.refresh(new_device)

    result = await db.execute(select(DeviceModel).where(DeviceModel.id == new_device.id))
    new_device = result.scalar_one_or_none()
    assert new_device is not None, "New device not found after creation"

    logger.info(
        json.dumps(
            {
                "action": "duplicate_device",
                "source_id": str(device_id),
                "new_id": str(new_device.id),
                "name": new_device.name,
            }
        )
    )

    return Device.from_device(new_device)
