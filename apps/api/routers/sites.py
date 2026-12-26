# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Site management endpoints."""

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..models import Device, InventoryObject, Site as SiteModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    BulkResourceActionRequest,
    BulkResourceActionResponse,
    BulkResourceActionResult,
    ConflictDetail,
    Site,
    SiteCreate,
    SiteTreeNode,
    SiteUpdate,
)
from ..soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter
from ..tenancy_orm import is_shared_org_row

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sites", tags=["sites"])

# Fields to include in audit log snapshots
SITE_AUDIT_FIELDS = [
    "id",
    "name",
    "description",
    "location",
    "tags",
    "parent_id",
]

SITE_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_ERROR_RESPONSES,
    409: {
        "description": "Site is externally managed and cannot be mutated locally",
        "model": ConflictDetail,
    },
}


def _is_external_site(site: SiteModel) -> bool:
    """Return True when the site identity is owned by an external provider."""
    return (getattr(site, "provider_id", "local") or "local") != "local"


def _raise_external_site_read_only() -> None:
    """Reject local mutations against provider-sourced site rows."""
    raise HTTPException(
        status_code=409,
        detail=(
            "External provider-sourced sites are read-only. Update the inventory provider "
            "source of truth, or duplicate the site to create a local copy."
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
    site_id: UUID,
    exc: HTTPException,
    *,
    name: str | None = None,
) -> BulkResourceActionResult:
    """Build a failed bulk-result row from an HTTPException."""
    return BulkResourceActionResult(
        id=site_id,
        name=name,
        status="error",
        status_code=exc.status_code,
        detail=_exception_detail_to_text(exc.detail),
    )


async def _get_site_or_404(db: AsyncSession, site_id: UUID) -> SiteModel:
    """Load a site or raise the existing not-found shape."""
    result = await db.execute(select(SiteModel).where(SiteModel.id == site_id))
    site = result.scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")
    return site


async def _soft_delete_site_record(
    site: SiteModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Soft-delete a loaded site without committing the transaction."""
    if site.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Site not found")

    if _is_external_site(site):
        _raise_external_site_read_only()

    children_result = await db.execute(
        select(SiteModel)
        .where(
            SiteModel.parent_id == site.id,
            SiteModel.deleted_at.is_(None),
        )
        .limit(1)
    )
    if children_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Cannot delete site with child sites")

    devices_result = await db.execute(
        select(Device)
        .where(
            Device.site_id == site.id,
            Device.deleted_at.is_(None),
        )
        .limit(1)
    )
    if devices_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Cannot delete site with assigned devices")

    before_state = entity_to_dict(site, SITE_AUDIT_FIELDS)

    site.deleted_at = datetime.now(UTC)
    site.deleted_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="site",
        resource_id=str(site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )


async def _restore_site_record(
    site: SiteModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Restore a loaded soft-deleted site without committing the transaction."""
    if site.deleted_at is None:
        raise HTTPException(status_code=400, detail="Site is not deleted")

    if _is_external_site(site):
        _raise_external_site_read_only()

    if site.parent_id:
        parent_result = await db.execute(select(SiteModel).where(SiteModel.id == site.parent_id))
        parent = parent_result.scalar_one_or_none()
        if parent and parent.deleted_at is not None:
            raise HTTPException(
                status_code=400,
                detail="Cannot restore site: parent site is deleted. Restore parent first.",
            )

    site.deleted_at = None
    site.deleted_by = None
    site.updated_at = datetime.now(UTC)
    site.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="site",
        resource_id=str(site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(site, SITE_AUDIT_FIELDS),
        entity=site,
    )


async def _permanent_delete_site_record(
    site: SiteModel,
    db: AsyncSession,
    actor_sub: str | None,
    actor_username: str | None,
) -> None:
    """Permanently delete a loaded soft-deleted site without committing."""
    if site.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Site must be soft-deleted first. Use DELETE /{id} to soft-delete.",
        )

    if _is_external_site(site):
        _raise_external_site_read_only()

    before_state = entity_to_dict(site, SITE_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="site",
        resource_id=str(site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(site)


def _selected_site_depth(site: SiteModel, site_map: dict[UUID, SiteModel]) -> int:
    """Return depth within the selected site subgraph for hierarchy-aware bulk ordering."""
    depth = 0
    parent_id = site.parent_id
    seen: set[UUID] = set()
    while parent_id is not None and parent_id in site_map and parent_id not in seen:
        seen.add(parent_id)
        depth += 1
        parent_id = site_map[parent_id].parent_id
    return depth


async def _bulk_mutate_sites(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession,
    *,
    action_name: str,
    success_status: Literal["deleted", "restored", "permanently_deleted"],
) -> BulkResourceActionResponse:
    """Apply a site mutation to multiple IDs and collect per-record failures."""
    actor_sub, actor_username = get_actor_info(principal)
    result = await db.execute(select(SiteModel).where(SiteModel.id.in_(request.ids)))
    site_map = {site.id: site for site in result.scalars().all()}
    results: dict[UUID, BulkResourceActionResult] = {}
    succeeded = 0

    if success_status == "restored":
        ordered_ids = sorted(
            request.ids,
            key=lambda site_id: (
                _selected_site_depth(site_map[site_id], site_map) if site_id in site_map else 10_000
            ),
        )
    else:
        ordered_ids = sorted(
            request.ids,
            key=lambda site_id: (
                _selected_site_depth(site_map[site_id], site_map) if site_id in site_map else -1
            ),
            reverse=True,
        )

    for site_id in ordered_ids:
        site = site_map.get(site_id)
        if site is None:
            results[site_id] = _bulk_error_result(
                site_id,
                HTTPException(status_code=404, detail="Site not found"),
            )
            continue

        try:
            if success_status == "deleted":
                await _soft_delete_site_record(site, db, actor_sub, actor_username)
            elif success_status == "restored":
                await _restore_site_record(site, db, actor_sub, actor_username)
            else:
                await _permanent_delete_site_record(site, db, actor_sub, actor_username)
        except HTTPException as exc:
            results[site_id] = _bulk_error_result(site_id, exc, name=site.name)
            continue

        succeeded += 1
        results[site_id] = BulkResourceActionResult(
            id=site_id,
            name=site.name,
            status=success_status,
            status_code=None,
            detail=None,
        )

    await db.commit()

    failed = len(request.ids) - succeeded
    logger.info(
        "Bulk site mutation completed",
        extra={
            "action": action_name,
            "resource_type": "site",
            "requested": len(request.ids),
            "succeeded": succeeded,
            "failed": failed,
        },
    )

    return BulkResourceActionResponse(
        total=len(request.ids),
        succeeded=succeeded,
        failed=failed,
        results=[results[site_id] for site_id in request.ids],
    )


@router.post("", response_model=Site, responses=SITE_MUTATION_RESPONSES)
async def create_site(
    request: SiteCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Site:
    """Create a new site in the hierarchy."""
    # Validate parent exists if specified (and not soft-deleted)
    if request.parent_id:
        result = await db.execute(
            select(SiteModel).where(
                SiteModel.id == request.parent_id,
                SiteModel.deleted_at.is_(None),
            )
        )
        parent = result.scalar_one_or_none()
        if not parent:
            raise HTTPException(status_code=404, detail="Parent site not found")
        if _is_external_site(parent):
            raise HTTPException(
                status_code=409,
                detail="Cannot create a local child site under an external provider-sourced site.",
            )

    actor_sub, actor_username = get_actor_info(principal)

    site = SiteModel(
        id=uuid4(),
        name=request.name,
        description=request.description,
        location=request.location,
        tags=request.tags,
        parent_id=request.parent_id,
        created_by=actor_sub,
    )
    db.add(site)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="site",
        resource_id=str(site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(site, SITE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(site)

    logger.info(f"Created site: id={site.id}, name={site.name}, parent_id={site.parent_id}")
    return Site.model_validate(site)


@router.get("", response_model=list[Site], responses=AUTH_ERROR_RESPONSES)
async def list_sites(
    db: AsyncSession = Depends(get_db),
    parent_id: UUID | None = None,
    include_children: bool = False,
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
) -> list[Site]:
    """List sites, optionally filtered by parent.

    By default, soft-deleted sites are hidden. ``include_deleted=true`` adds
    them; ``deleted_only=true`` lists only them.
    """
    query = select(SiteModel).order_by(SiteModel.name)
    query = query.where(
        *deleted_filter(
            SiteModel.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
        )
    )

    if parent_id:
        # Get sites under specific parent
        query = query.where(SiteModel.parent_id == parent_id)
    elif not include_children:
        # Get only root sites (no parent)
        query = query.where(SiteModel.parent_id.is_(None))

    result = await db.execute(query)
    sites = result.scalars().all()
    sources = await _live_sources(db, sites)
    items = []
    for s in sites:
        item = Site.model_validate(s)
        item.shared = is_shared_org_row(s)
        _set_source(item, sources.get(s.id))
        items.append(item)
    return items


async def _live_sources(
    db: AsyncSession, sites: Sequence[SiteModel]
) -> dict[UUID, InventoryObject]:
    """The source object of each site whose link is readable, keyed by site id.

    A link is read only while its object is live and the site's own: a tombstone, or
    a row of another org or provider, is no source. Projection clears such links on
    the next sync; until then a read must not show them. One query for all sites.
    """
    linked = [site for site in sites if site.source_object_id is not None]
    if not linked:
        return {}
    objects = {
        obj.id: obj
        for obj in (
            await db.execute(
                select(InventoryObject).where(
                    InventoryObject.id.in_({site.source_object_id for site in linked}),
                    InventoryObject.deleted_at.is_(None),
                )
            )
        ).scalars()
    }
    sources: dict[UUID, InventoryObject] = {}
    for site in linked:
        obj = objects.get(site.source_object_id)
        if obj is not None and obj.org_id == site.org_id and obj.provider_id == site.provider_id:
            sources[site.id] = obj
    return sources


def _set_source(response: Site, source: InventoryObject | None) -> None:
    response.source_object_id = source.id if source is not None else None
    response.source_object_type = source.object_type if source is not None else None


@router.post(
    "/bulk/delete",
    response_model=BulkResourceActionResponse,
    responses=SITE_MUTATION_RESPONSES,
)
async def bulk_delete_sites(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Soft-delete multiple sites with per-site success/failure results."""
    return await _bulk_mutate_sites(
        request,
        principal,
        db,
        action_name="bulk_soft_delete_sites",
        success_status="deleted",
    )


@router.post(
    "/bulk/restore",
    response_model=BulkResourceActionResponse,
    responses=SITE_MUTATION_RESPONSES,
)
async def bulk_restore_sites(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Restore multiple soft-deleted sites with per-site results."""
    return await _bulk_mutate_sites(
        request,
        principal,
        db,
        action_name="bulk_restore_sites",
        success_status="restored",
    )


@router.post(
    "/bulk/permanent",
    response_model=BulkResourceActionResponse,
    responses=SITE_MUTATION_RESPONSES,
)
async def bulk_permanent_delete_sites(
    request: BulkResourceActionRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> BulkResourceActionResponse:
    """Permanently delete multiple soft-deleted sites with per-site results."""
    return await _bulk_mutate_sites(
        request,
        principal,
        db,
        action_name="bulk_permanent_delete_sites",
        success_status="permanently_deleted",
    )


@router.get(
    "/tree",
    response_model=list[SiteTreeNode],
    responses=AUTH_ERROR_RESPONSES,
)
async def get_site_tree(
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = False,
) -> list[SiteTreeNode]:
    """Get full site hierarchy as a tree structure."""
    # Fetch all sites (excluding soft-deleted by default)
    query = select(SiteModel).order_by(SiteModel.name)
    if not include_deleted:
        query = query.where(SiteModel.deleted_at.is_(None))

    result = await db.execute(query)
    all_sites = result.scalars().all()

    # Get device counts per site (only non-deleted devices)
    device_counts: dict[UUID, int] = {}
    device_query = (
        select(Device.site_id, func.count(Device.id))
        .where(Device.site_id.isnot(None), Device.deleted_at.is_(None))
        .group_by(Device.site_id)
    )
    device_result = await db.execute(device_query)
    for site_id, count in device_result.all():
        device_counts[site_id] = count

    # Build tree structure
    site_dict: dict[UUID, SiteTreeNode] = {}
    root_nodes: list[SiteTreeNode] = []

    for site in all_sites:
        node = SiteTreeNode(
            id=site.id,
            provider_id=site.provider_id,
            external_id=site.external_id,
            display_name=site.display_name,
            name=site.name,
            description=site.description,
            location=site.location,
            tags=site.tags,
            descriptive=site.descriptive,
            parent_id=site.parent_id,
            created_at=site.created_at,
            # Explicit: SiteTreeNode is hand-constructed, so an omitted field
            # silently falls back to its default and the Stale badge never shows.
            sync_status=cast(
                Literal["active", "stale"], getattr(site, "sync_status", "active") or "active"
            ),
            last_seen_at=getattr(site, "last_seen_at", None),
            device_count=device_counts.get(site.id, 0),
            shared=is_shared_org_row(site),
        )
        site_dict[site.id] = node

    # Build parent-child relationships
    for site in all_sites:
        node = site_dict[site.id]
        if site.parent_id and site.parent_id in site_dict:
            site_dict[site.parent_id].children.append(node)
        else:
            root_nodes.append(node)

    return root_nodes


@router.get(
    "/{site_id}",
    response_model=Site,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_site(
    site_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Site:
    """Get a site by ID."""
    result = await db.execute(select(SiteModel).where(SiteModel.id == site_id))
    site = result.scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")
    response = Site.model_validate(site)
    response.shared = is_shared_org_row(site)
    _set_source(response, (await _live_sources(db, [site])).get(site.id))
    return response


@router.patch(
    "/{site_id}",
    response_model=Site,
    responses=SITE_MUTATION_RESPONSES,
)
async def update_site(
    site_id: UUID,
    request: SiteUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Site:
    """Update a site."""
    result = await db.execute(select(SiteModel).where(SiteModel.id == site_id))
    site = result.scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    # Don't allow updating soft-deleted sites
    if site.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Site not found")

    if _is_external_site(site):
        _raise_external_site_read_only()

    # Capture before state for audit
    before_state = entity_to_dict(site, SITE_AUDIT_FIELDS)

    # Validate parent_id if being changed (must not be soft-deleted)
    update_data = request.model_dump(exclude_unset=True)
    if "parent_id" in update_data and update_data["parent_id"]:
        if update_data["parent_id"] == site_id:
            raise HTTPException(status_code=400, detail="Site cannot be its own parent")
        parent_result = await db.execute(
            select(SiteModel).where(
                SiteModel.id == update_data["parent_id"],
                SiteModel.deleted_at.is_(None),
            )
        )
        parent = parent_result.scalar_one_or_none()
        if not parent:
            raise HTTPException(status_code=404, detail="Parent site not found")
        if _is_external_site(parent):
            raise HTTPException(
                status_code=409,
                detail="Cannot move a local site under an external provider-sourced site.",
            )

    actor_sub, actor_username = get_actor_info(principal)

    for field, value in update_data.items():
        setattr(site, field, value)

    site.updated_at = datetime.now(UTC)
    site.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="site",
        resource_id=str(site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(site, SITE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(site)

    logger.info(f"Updated site: id={site.id}, name={site.name}")
    return Site.model_validate(site)


@router.delete(
    "/{site_id}",
    status_code=204,
    responses=SITE_MUTATION_RESPONSES,
)
async def delete_site(
    site_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a site (fails if it has non-deleted children or devices)."""
    actor_sub, actor_username = get_actor_info(principal)
    site = await _get_site_or_404(db, site_id)
    await _soft_delete_site_record(site, db, actor_sub, actor_username)

    await db.commit()

    logger.info(f"Soft-deleted site: id={site_id}")


@router.post(
    "/{site_id}/restore",
    response_model=Site,
    responses=SITE_MUTATION_RESPONSES,
)
async def restore_site(
    site_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Site:
    """Restore a soft-deleted site."""
    actor_sub, actor_username = get_actor_info(principal)
    site = await _get_site_or_404(db, site_id)
    await _restore_site_record(site, db, actor_sub, actor_username)

    await db.commit()
    await db.refresh(site)

    logger.info(f"Restored site: id={site_id}")

    return Site.model_validate(site)


@router.delete(
    "/{site_id}/permanent",
    status_code=204,
    responses=SITE_MUTATION_RESPONSES,
)
async def permanent_delete_site(
    site_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted site.

    This action is irreversible. Admin role required.
    Site must be soft-deleted first.
    """
    actor_sub, actor_username = get_actor_info(principal)
    site = await _get_site_or_404(db, site_id)
    await _permanent_delete_site_record(site, db, actor_sub, actor_username)
    await db.commit()

    logger.info(f"Permanently deleted site: id={site_id}")


@router.post(
    "/{site_id}/duplicate",
    response_model=Site,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def duplicate_site(
    site_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> Site:
    """Duplicate a site.

    Creates a copy with name '<original> (copy)' as a sibling (same parent).
    Does not duplicate child sites.
    """
    result = await db.execute(select(SiteModel).where(SiteModel.id == site_id))
    site = result.scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    # Don't allow duplicating soft-deleted sites
    if site.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Site not found")

    # The copy is local and lands beside the original, so it would become a
    # local child of the original's parent -- the arrangement create_site and
    # update_site refuse when that parent is provider-sourced.
    if site.parent_id is not None:
        parent = (
            await db.execute(select(SiteModel).where(SiteModel.id == site.parent_id))
        ).scalar_one_or_none()
        if parent is not None and _is_external_site(parent):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot duplicate this site: the copy would be a local child site "
                    "under an external provider-sourced site."
                ),
            )

    actor_sub, actor_username = get_actor_info(principal)

    # Generate new name with (copy) suffix, ensure uniqueness (exclude soft-deleted)
    base_name = f"{site.name} (copy)"
    new_name = base_name
    counter = 1
    while True:
        existing = await db.execute(
            select(SiteModel).where(
                SiteModel.name == new_name,
                SiteModel.deleted_at.is_(None),
            )
        )
        if not existing.scalar_one_or_none():
            break
        counter += 1
        new_name = f"{base_name} {counter}"

    new_site = SiteModel(
        id=uuid4(),
        name=new_name,
        description=site.description,
        location=site.location,
        tags=site.tags.copy() if site.tags else {},
        parent_id=site.parent_id,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(new_site)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="duplicate",
        outcome="success",
        resource_type="site",
        resource_id=str(new_site.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(new_site, SITE_AUDIT_FIELDS),
        extra_details={"source_id": str(site_id)},
    )

    await db.commit()
    await db.refresh(new_site)

    logger.info(f"Duplicated site: source_id={site_id}, new_id={new_site.id}, name={new_site.name}")
    return Site.model_validate(new_site)
