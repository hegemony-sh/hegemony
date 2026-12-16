# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory provider management and query endpoints."""

import json
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import (
    Boolean,
    Float,
    Integer,
    String,
    cast as sa_cast,
    delete,
    false,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hegemony_inventory_sdk import ObjectTypeSpec
from packages.core.enums import AuditAction

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Device, InventoryObject, InventoryProviderConfig, InventorySyncHistory, Site
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ConflictDetail,
    ErrorDetail,
    InventoryObjectListResponse,
    InventoryObjectRead,
    InventoryObjectTypeCountsResponse,
    InventoryObjectTypeManifest,
    InventoryObjectTypeRelationshipManifest,
    InventoryObjectTypesResponse,
    InventoryObjectTypeUIHints,
    InventoryPluginInfo,
    InventoryPluginsResponse,
    InventoryProjectionPlan,
    InventoryProjectionPlanEntry,
    InventoryProjectionPlanTarget,
    InventoryProviderConfigCreate,
    InventoryProviderConfigListResponse,
    InventoryProviderConfigRead,
    InventoryProviderConfigUpdate,
    InventoryProviderDiscoveryResponse,
    InventoryProviderInventoryPurgeResponse,
    InventoryProviderInventorySummary,
    InventoryProviderInventorySummaryListResponse,
    InventoryProviderSyncHistoryResponse,
    InventoryProviderSyncTriggerResponse,
    InventoryProviderTestResponse,
    InventoryProviderTypeInfo,
    InventoryProviderTypesResponse,
    InventoryReferencedBy,
    InventoryReferenceGroup,
    InventoryReferencingListResponse,
    InventoryReferencingObject,
    InventorySyncHistoryItem,
)
from ..services.inventory.cache import get_preview_cache
from ..services.inventory.config_models import (
    ProviderConfigError,
    inspect_provider_config,
    validate_provider_config,
)
from ..services.inventory.discovery import (
    ProviderDoesNotDiscoverError,
    available_object_type,
    available_object_types,
    discover_provider_object_types,
    ensure_provider_discovery,
    object_types_by_provider,
    object_types_for_provider,
)
from ..services.inventory.errors import InventoryProviderError
from ..services.inventory.object_type_selection import normalize_object_type_selection
from ..services.inventory.provider import ProviderCallContext, SiteRef
from ..services.inventory.references import referenced_by_groups, referencing_page
from ..services.inventory.registry import (
    derive_provider_id,
    get_provider,
    is_known_provider_type,
    list_loaded_plugins,
    list_object_types,
    list_provider_types,
    provider_name_taken_error,
    reserved_provider_name_error,
)
from ..services.inventory.sync import (
    SyncConflictError,
    SyncProviderDisabledError,
    SyncProviderNotFoundError,
    run_provider_sync,
)
from ..services.inventory.watermarks import forget_watermarks
from ..tenancy import OrgContext
from ..tenancy_orm import org_filter, org_read_filter

router = APIRouter(prefix="/inventory", tags=["inventory"])

NOT_FOUND_RESPONSE = {404: {"description": "Provider config not found", "model": ErrorDetail}}
PROVIDER_CREATE_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    400: {"description": "Invalid provider config", "model": ErrorDetail},
    409: {"description": "Inventory provider config conflict", "model": ConflictDetail},
}
PROVIDER_UPDATE_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    **NOT_FOUND_RESPONSE,
    400: {"description": "Invalid provider config", "model": ErrorDetail},
}
PROVIDER_ACTION_RESPONSES = {**AUTH_ERROR_RESPONSES, **NOT_FOUND_RESPONSE}
PROVIDER_PURGE_RESPONSES = {
    **PROVIDER_ACTION_RESPONSES,
    400: {"description": "Provider inventory cannot be purged", "model": ErrorDetail},
    409: {"description": "Provider inventory has local references", "model": ConflictDetail},
}
PROVIDER_SYNC_RESPONSES = {
    **PROVIDER_ACTION_RESPONSES,
    409: {
        "description": "Sync already in progress, or the provider is disabled",
        "model": ErrorDetail,
    },
}
PROVIDER_DISCOVER_RESPONSES = {
    **PROVIDER_ACTION_RESPONSES,
    409: {"description": "Provider type cannot describe its instance", "model": ErrorDetail},
    502: {"description": "The provider failed while describing its instance", "model": ErrorDetail},
}
INVENTORY_OBJECT_SORT_COLUMNS = {
    "name": InventoryObject.name,
    "external_id": InventoryObject.external_id,
    "provider_id": InventoryObject.provider_id,
    "last_seen_at": InventoryObject.last_seen_at,
    "sync_status": InventoryObject.sync_status,
}
INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS = [
    "id",
    "provider_type",
    "name",
    "enabled",
    "config_version",
    "sync_interval_seconds",
    "object_types",
    "step_sync_enabled",
    "deleted_at",
    "deleted_by",
]


def _serialize_site_ref(site: SiteRef | None) -> dict[str, object] | None:
    if site is None:
        return None
    return {
        "provider_id": site.provider_id,
        "external_id": site.external_id,
        "name": site.name,
        "parent_external_id": site.parent_external_id,
        "location": site.location,
        "tags": site.tags,
        "descriptive": site.descriptive,
    }


def _serialize_provider_config(
    row: InventoryProviderConfig, served: Sequence[str] = ()
) -> InventoryProviderConfigRead:
    config_view = inspect_provider_config(row.provider_type, row.config)
    config_redacted = config_view.redacted
    last_sync_status_raw = row.last_sync_status
    last_sync_status = cast(
        Literal["running", "ok", "partial", "error"] | None,
        last_sync_status_raw
        if last_sync_status_raw in ("running", "ok", "partial", "error")
        else None,
    )
    return InventoryProviderConfigRead(
        id=row.id,
        provider_type=row.provider_type,
        name=row.name,
        enabled=row.enabled,
        config_version=row.config_version,
        config_redacted=config_redacted,
        config_valid=config_view.valid,
        config_errors=list(config_view.errors),
        last_tested_at=row.last_tested_at,
        last_test_ok=row.last_test_ok,
        last_test_error=row.last_test_error,
        sync_interval_seconds=int(row.sync_interval_seconds or 0),
        delta_sync_enabled=bool(row.delta_sync_enabled),
        step_sync_enabled=bool(row.step_sync_enabled),
        # None only until the row is flushed and the column default applies. Written
        # this way rather than `or 86400` because zero is a real setting here --
        # "reconcile on every pass" -- and the usual idiom would quietly turn it into a
        # day.
        full_reconcile_interval_seconds=(
            86400
            if row.full_reconcile_interval_seconds is None
            else int(row.full_reconcile_interval_seconds)
        ),
        object_types=list(row.object_types) if row.object_types is not None else None,
        served_object_types=list(served),
        last_sync_at=row.last_sync_at,
        last_sync_status=last_sync_status,
        last_sync_error=row.last_sync_error,
        next_sync_at=row.next_sync_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
        deleted_at=row.deleted_at,
        deleted_by=row.deleted_by,
    )


def _validate_provider_config(
    provider_type: str, config: dict, *, provider_id: str | None = None
) -> tuple[dict, dict]:
    try:
        return validate_provider_config(provider_type, config, provider_id=provider_id)
    except ProviderConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _object_types_or_400(
    provider_type: str, selection: list[str] | None, *, discovered: Iterable[str] = ()
) -> list[str] | None:
    """Normalize an ``object_types`` selection, or 400 naming the types nothing serves."""
    try:
        return normalize_object_type_selection(provider_type, selection, discovered=discovered)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _merge_provider_config_update(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    """Merge an edit payload over stored provider config.

    The UI edits a redacted/safe config view. Future providers may omit internal
    config fields from that view, so omitted top-level keys must be preserved
    instead of treating the submitted payload as a wholesale replacement.
    """
    return {**(existing or {}), **incoming}


def _empty_inventory_summary_counts() -> dict[str, int]:
    return {
        "device_count": 0,
        "site_count": 0,
        "object_count": 0,
        "sync_history_count": 0,
    }


async def _get_provider_config_in_org(
    db: AsyncSession,
    provider_id: str,
    org: OrgContext,
    *,
    include_deleted: bool = False,
) -> InventoryProviderConfig:
    """Fetch one provider config, scoped to the active org, or 404.

    ``inventory_provider_configs`` is org-scoped, but these routes classify as
    platform (admin-only), so the session SELECT net only scopes them when a
    concrete org resolved — and would fall back to unscoped otherwise. Filtering
    explicitly on the active org makes provider management deterministically
    per-org (consistent with ``create_provider_config``, which stamps the active
    org), instead of flipping between default-org-only and all-orgs.
    """
    row = (
        await db.execute(
            select(InventoryProviderConfig).where(
                InventoryProviderConfig.id == provider_id,
                org_filter(InventoryProviderConfig, org),
            )
        )
    ).scalar_one_or_none()
    if row is None or (not include_deleted and row.deleted_at is not None):
        raise HTTPException(status_code=404, detail="Provider config not found")
    return row


def _inventory_summary_from_counts(
    provider_id: str,
    config: InventoryProviderConfig | None,
    counts: dict[str, int],
) -> InventoryProviderInventorySummary:
    device_count = counts.get("device_count", 0)
    site_count = counts.get("site_count", 0)
    object_count = counts.get("object_count", 0)
    return InventoryProviderInventorySummary(
        provider_id=provider_id,
        provider_exists=config is not None,
        provider_deleted=bool(config and config.deleted_at is not None),
        provider_type=config.provider_type if config else None,
        provider_name=config.name if config else None,
        device_count=device_count,
        site_count=site_count,
        object_count=object_count,
        sync_history_count=counts.get("sync_history_count", 0),
        total_count=device_count + site_count + object_count,
    )


async def _count_provider_inventory(
    db: AsyncSession, provider_id: str, org: OrgContext
) -> InventoryProviderInventorySummary:
    config = (
        await db.execute(
            select(InventoryProviderConfig).where(
                InventoryProviderConfig.id == provider_id,
                org_filter(InventoryProviderConfig, org),
            )
        )
    ).scalar_one_or_none()
    counts = _empty_inventory_summary_counts()
    counts["device_count"] = int(
        await db.scalar(
            select(func.count())
            .select_from(Device)
            .where(Device.provider_id == provider_id, org_filter(Device, org))
        )
        or 0
    )
    counts["site_count"] = int(
        await db.scalar(
            select(func.count())
            .select_from(Site)
            .where(Site.provider_id == provider_id, org_filter(Site, org))
        )
        or 0
    )
    counts["object_count"] = int(
        await db.scalar(
            select(func.count())
            .select_from(InventoryObject)
            .where(InventoryObject.provider_id == provider_id, org_filter(InventoryObject, org))
        )
        or 0
    )
    counts["sync_history_count"] = int(
        await db.scalar(
            select(func.count())
            .select_from(InventorySyncHistory)
            .where(
                InventorySyncHistory.provider_config_id == provider_id,
                org_filter(InventorySyncHistory, org),
            )
        )
        or 0
    )
    return _inventory_summary_from_counts(provider_id, config, counts)


async def _provider_counts_by_id(
    db: AsyncSession,
    model: type[Device] | type[Site] | type[InventoryObject],
    org: OrgContext,
) -> dict[str, int]:
    provider_column = model.provider_id
    rows = (
        await db.execute(
            select(provider_column, func.count())
            .where(provider_column != "local", org_filter(model, org))
            .group_by(provider_column)
        )
    ).all()
    return {str(provider_id): int(count or 0) for provider_id, count in rows}


@router.get(
    "/provider-types", response_model=InventoryProviderTypesResponse, responses=AUTH_ERROR_RESPONSES
)
async def get_provider_types() -> InventoryProviderTypesResponse:
    """List registered inventory provider types and configuration schemas."""
    infos = [
        InventoryProviderTypeInfo(
            provider_type=item.provider_type,
            display_name=item.display_name,
            description=item.description,
            capabilities=item.capabilities,
            supported_resources=item.supported_resources,
            config_schema=item.config_schema,
            default_config=item.default_config,
        )
        for item in list_provider_types()
    ]
    return InventoryProviderTypesResponse(items=infos)


def _object_type_manifest(spec: ObjectTypeSpec) -> InventoryObjectTypeManifest:
    return InventoryObjectTypeManifest(
        id=spec.id,
        display_name=spec.display_name,
        plural=spec.plural,
        description=spec.description,
        group=spec.group,
        field_schema=dict(spec.field_schema),
        query_schema=dict(spec.query_schema),
        identity_keys=list(spec.identity_keys),
        relationships=[
            InventoryObjectTypeRelationshipManifest(
                rel=relationship.rel,
                target_object_type=relationship.target_object_type,
                label=relationship.label,
                many=relationship.many,
            )
            for relationship in spec.relationships
        ],
        ui=InventoryObjectTypeUIHints(
            icon=spec.ui.icon,
            columns=list(spec.ui.columns),
            detail_layout=list(spec.ui.detail_layout),
            search_fields=list(spec.ui.search_fields),
            default_sort=spec.ui.default_sort,
            custom_component=spec.ui.custom_component,
        ),
    )


def _inventory_object_attribute_fields(spec: ObjectTypeSpec) -> set[str]:
    """Return manifest-declared JSON attribute fields usable by list operations."""
    fields: set[str] = set()
    for field in (*spec.ui.columns, *spec.ui.search_fields):
        if isinstance(field, str) and field:
            fields.add(field)

    properties = spec.field_schema.get("properties")
    if isinstance(properties, dict):
        fields.update(key for key in properties if isinstance(key, str) and key)
    return fields


def _inventory_object_property_schema(spec: ObjectTypeSpec, field: str) -> dict[str, Any]:
    properties = spec.field_schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    schema = properties.get(field)
    return schema if isinstance(schema, dict) else {}


def _schema_type(schema: dict[str, Any]) -> str | None:
    declared = schema.get("type")
    if isinstance(declared, list):
        return next((item for item in declared if item != "null"), None)
    return declared if isinstance(declared, str) else None


def _json_text_value(column: Any, key: str, dialect_name: str) -> Any:
    """Return a JSON object key as text for the active SQL dialect."""
    if dialect_name == "sqlite":
        return func.json_extract(column, f"$.{json.dumps(key)}")
    return column[key].astext


def _inventory_object_field_expression(
    spec: ObjectTypeSpec,
    field: str,
    dialect_name: str,
) -> Any | None:
    """Resolve an inventory-object list field to a SQL expression."""
    if field in INVENTORY_OBJECT_SORT_COLUMNS:
        return INVENTORY_OBJECT_SORT_COLUMNS[field]
    if field in _inventory_object_attribute_fields(spec):
        expression = _json_text_value(InventoryObject.attributes, field, dialect_name)
        field_type = _schema_type(_inventory_object_property_schema(spec, field))
        if field_type in {"array", "object"}:
            return None
        if field_type == "boolean":
            return sa_cast(expression, Boolean)
        if field_type == "integer":
            return sa_cast(expression, Integer)
        if field_type == "number":
            return sa_cast(expression, Float)
        return expression
    return None


def _inventory_object_filter_params(
    request: Request,
    spec: ObjectTypeSpec,
    dialect_name: str,
) -> list[Any]:
    """Build field-specific contains filters from DataTable filter query params."""
    clauses: list[Any] = []
    for key, value in request.query_params.multi_items():
        if not key.startswith("filter_"):
            continue
        field = key.removeprefix("filter_")
        filter_text = value.strip()
        if not field or not filter_text:
            continue
        expression = _inventory_object_field_expression(spec, field, dialect_name)
        if expression is None:
            continue
        schema = _inventory_object_property_schema(spec, field)
        field_type = _schema_type(schema)
        enum_values = schema.get("enum")
        if field_type == "boolean":
            normalized = filter_text.lower()
            if normalized in {"true", "false"}:
                clauses.append(expression == (normalized == "true"))
            else:
                clauses.append(false())
        elif field_type == "integer":
            try:
                clauses.append(expression == int(filter_text))
            except ValueError:
                clauses.append(false())
        elif field_type == "number":
            try:
                clauses.append(expression == float(filter_text))
            except ValueError:
                clauses.append(false())
        elif isinstance(enum_values, list):
            clauses.append(expression == filter_text)
        else:
            clauses.append(sa_cast(expression, String).ilike(f"%{filter_text}%"))
    return clauses


def _apply_inventory_object_sort(
    query: Any,
    spec: ObjectTypeSpec,
    *,
    sort_by: str,
    sort_dir: Literal["asc", "desc"],
    dialect_name: str,
) -> Any:
    """Apply stable manifest-aware ordering for generic inventory objects."""
    explicit_sort = sort_by.strip() if isinstance(sort_by, str) else ""
    requested_sort = explicit_sort or spec.ui.default_sort or "name"
    effective_direction = sort_dir
    if not explicit_sort and requested_sort.startswith("-"):
        requested_sort = requested_sort.removeprefix("-")
        effective_direction = "desc"
    sort_expression = _inventory_object_field_expression(spec, requested_sort, dialect_name)
    if sort_expression is None:
        sort_expression = InventoryObject.name
    direction_expression = (
        sort_expression.desc() if effective_direction == "desc" else sort_expression.asc()
    )
    return query.order_by(direction_expression, InventoryObject.id.asc())


@router.get(
    "/object-types", response_model=InventoryObjectTypesResponse, responses=AUTH_ERROR_RESPONSES
)
async def get_object_types(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    provider_id: Annotated[
        str | None,
        Query(
            description=(
                "Merge discovered fields and filters from this provider only. Omit for "
                "the organization-wide union used by inventory browse pages."
            )
        ),
    ] = None,
    provider_type: Annotated[
        str | None,
        Query(
            description=(
                "Return only the registered manifest for this provider type. Used before "
                "a provider instance exists; cannot include another instance's discovery."
            )
        ),
    ] = None,
) -> InventoryObjectTypesResponse:
    """List the inventory object types the platform can render, and their UI manifests.

    Registered *and* discovered. A plugin registers what a provider of its type can read
    in general; an instance that has described itself contributes the families only it
    serves -- its NetBox plugins' models, its custom fields, whatever its release adds.
    Without the second half a discovered family syncs into rows that no page can list.
    """
    effective_provider_type = provider_type
    if provider_type is not None and not is_known_provider_type(provider_type):
        raise HTTPException(
            status_code=400, detail=f"Unknown inventory provider_type: {provider_type}"
        )
    if provider_id is not None:
        row = await _get_provider_config_in_org(db, provider_id, org)
        if provider_type is not None and provider_type != row.provider_type:
            raise HTTPException(
                status_code=400, detail="provider_id and provider_type do not match"
            )
        effective_provider_type = row.provider_type
        if row.provider_type == "netbox":
            try:
                async with db.begin_nested():
                    await ensure_provider_discovery(db, provider_id=provider_id)
                await db.commit()
            except InventoryProviderError:
                # The explicit discovery action reports the error; the editor remains
                # usable for repairing credentials or connection settings.
                pass
    return InventoryObjectTypesResponse(
        items=[
            _object_type_manifest(spec)
            for spec in await available_object_types(
                db,
                org=org,
                provider_id=provider_id,
                provider_type=effective_provider_type,
            )
        ]
    )


@router.get(
    "/object-types/counts",
    response_model=InventoryObjectTypeCountsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_object_type_counts(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_stale: Annotated[
        bool, Query(description="Count stale provider-sourced objects too")
    ] = False,
    provider_id: Annotated[
        str | None,
        Query(
            description=(
                "Count only the objects this provider synced. Omit for the "
                "organization-wide counts used by inventory browse pages."
            )
        ),
    ] = None,
) -> InventoryObjectTypeCountsResponse:
    """How many objects of each type exist, so a caller can skip the empty ones.

    A plugin declares every object type it *can* serve, which is a much longer list than
    any one estate holds: a provider reads the families its config names, and the rest
    have no rows. A navigation or landing page built from the registry alone would
    therefore offer mostly empty pages. One grouped count, filtered exactly as the object
    lists are, is enough to show only what is there.

    Types absent from the result have no objects; types present but unregistered are rows
    a plugin that is no longer installed left behind, and have no page to open.

    Counted in the active organization, as the lists are. With ``provider_id`` only that
    provider's rows count, so a provider's page shows what it synced rather than every
    provider's total for a type they share. An unknown id simply counts nothing.
    """
    filters = [InventoryObject.deleted_at.is_(None), org_read_filter(InventoryObject, org)]
    if not include_stale:
        filters.append(InventoryObject.sync_status == "active")
    if provider_id is not None:
        filters.append(InventoryObject.provider_id == provider_id)
    rows = (
        await db.execute(
            select(InventoryObject.object_type, func.count())
            .where(*filters)
            .group_by(InventoryObject.object_type)
        )
    ).all()
    return InventoryObjectTypeCountsResponse(
        counts={str(object_type): int(count or 0) for object_type, count in rows}
    )


@router.get("/plugins", response_model=InventoryPluginsResponse, responses=AUTH_ERROR_RESPONSES)
async def get_inventory_plugins() -> InventoryPluginsResponse:
    """List installed out-of-tree inventory plugins and the types they register."""
    return InventoryPluginsResponse(
        plugins=[
            InventoryPluginInfo(
                name=plugin.name, distribution=plugin.distribution, version=plugin.version
            )
            for plugin in list_loaded_plugins()
        ],
        provider_types=[item.provider_type for item in list_provider_types()],
        object_types=[spec.id for spec in list_object_types()],
    )


@router.get(
    "/provider-inventory",
    response_model=InventoryProviderInventorySummaryListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_provider_inventory_summaries(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderInventorySummaryListResponse:
    """List imported inventory counts by provider id, including orphaned provider ids.

    Scoped to the active org explicitly, like every other provider route (see
    ``_get_provider_config_in_org``): without it an admin request that resolves
    no org would total every organization's inventory.
    """
    configs = (
        (
            await db.execute(
                select(InventoryProviderConfig).where(org_filter(InventoryProviderConfig, org))
            )
        )
        .scalars()
        .all()
    )
    configs_by_id = {config.id: config for config in configs}
    counts_by_id: dict[str, dict[str, int]] = {
        config.id: _empty_inventory_summary_counts() for config in configs
    }

    for key, values in (
        ("device_count", await _provider_counts_by_id(db, Device, org)),
        ("site_count", await _provider_counts_by_id(db, Site, org)),
        ("object_count", await _provider_counts_by_id(db, InventoryObject, org)),
    ):
        for provider_id, count in values.items():
            counts_by_id.setdefault(provider_id, _empty_inventory_summary_counts())[key] = count

    history_rows = (
        await db.execute(
            select(InventorySyncHistory.provider_config_id, func.count())
            .where(org_filter(InventorySyncHistory, org))
            .group_by(InventorySyncHistory.provider_config_id)
        )
    ).all()
    for provider_id, count in history_rows:
        counts_by_id.setdefault(str(provider_id), _empty_inventory_summary_counts())[
            "sync_history_count"
        ] = int(count or 0)

    summaries = [
        _inventory_summary_from_counts(provider_id, configs_by_id.get(provider_id), counts)
        for provider_id, counts in counts_by_id.items()
    ]
    summaries.sort(key=lambda item: (item.provider_exists, item.provider_id))
    return InventoryProviderInventorySummaryListResponse(items=summaries)


@router.get(
    "/objects/{object_type}",
    response_model=InventoryObjectListResponse,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def list_inventory_objects(
    request: Request,
    object_type: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    page: Annotated[int, Query(ge=1, description="Page number (1-based)")] = 1,
    per_page: Annotated[int, Query(ge=1, le=500, description="Items per page")] = 50,
    include_stale: Annotated[
        bool, Query(description="Include stale provider-sourced objects")
    ] = False,
    provider_id: Annotated[
        list[str] | None,
        Query(
            description=(
                "Only objects from these providers (exact provider ids; repeat the "
                "parameter to select several)"
            )
        ),
    ] = None,
    q: Annotated[
        str | None,
        Query(description="Search name, external ID, and manifest search fields"),
    ] = None,
    sort_by: Annotated[str, Query(description="Sort field from the object manifest")] = "",
    sort_dir: Annotated[Literal["asc", "desc"], Query(description="Sort direction")] = "asc",
) -> InventoryObjectListResponse:
    """List materialized generic inventory objects of a registered object type."""
    spec = await available_object_type(db, org=org, object_type=object_type)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown inventory object type: {object_type}")
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"
    filters = [
        InventoryObject.object_type == object_type,
        InventoryObject.deleted_at.is_(None),
        org_read_filter(InventoryObject, org),
    ]
    if not include_stale:
        filters.append(InventoryObject.sync_status == "active")
    # One object-type page lists every provider's rows together, so this is how a
    # provider page links to "its" prefixes and how the list's Provider filter works.
    provider_ids = sorted({value.strip() for value in provider_id or [] if value.strip()})
    if provider_ids:
        filters.append(InventoryObject.provider_id.in_(provider_ids))

    query_text = q.strip() if isinstance(q, str) and q.strip() else None
    if query_text:
        pattern = f"%{query_text}%"
        search_expressions = [
            InventoryObject.name.ilike(pattern),
            InventoryObject.external_id.ilike(pattern),
        ]
        seen_fields = {"name", "external_id"}
        for field in spec.ui.search_fields:
            if field in seen_fields:
                continue
            expression = _inventory_object_field_expression(spec, field, dialect_name)
            if expression is not None:
                search_expressions.append(sa_cast(expression, String).ilike(pattern))
                seen_fields.add(field)
        filters.append(or_(*search_expressions))
    filters.extend(_inventory_object_filter_params(request, spec, dialect_name))

    base_query = select(InventoryObject).where(*filters)
    total = int(
        (await db.execute(select(func.count()).select_from(base_query.subquery()))).scalar_one()
        or 0
    )
    total_pages = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    query = (
        _apply_inventory_object_sort(
            base_query,
            spec,
            sort_by=sort_by,
            sort_dir=sort_dir,
            dialect_name=dialect_name,
        )
        .offset(offset)
        .limit(per_page)
    )
    rows = (await db.execute(query)).scalars().all()
    return InventoryObjectListResponse(
        items=[InventoryObjectRead.model_validate(row) for row in rows],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get(
    "/objects/{object_type}/resolve",
    response_model=InventoryObjectRead,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def resolve_inventory_object(
    object_type: str,
    provider_id: str,
    external_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryObjectRead:
    """Resolve a relationship target by its stable provider identity.

    Scoped to the caller's org (plus the shared org) explicitly, like the sibling list
    and detail reads: a provider id is guessable and an external id is the source's,
    so without the filter the same identity in another tenant would resolve.
    """
    row = (
        await db.execute(
            select(InventoryObject).where(
                InventoryObject.object_type == object_type,
                InventoryObject.provider_id == provider_id,
                InventoryObject.external_id == external_id,
                InventoryObject.deleted_at.is_(None),
                org_read_filter(InventoryObject, org),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Inventory relationship target not found")
    return InventoryObjectRead.model_validate(row)


@router.get(
    "/objects/{object_type}/{object_id}",
    response_model=InventoryObjectRead,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def get_inventory_object(
    object_type: str,
    object_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> InventoryObjectRead:
    """Get one materialized generic inventory object by id."""
    row = (
        await db.execute(
            select(InventoryObject).where(
                InventoryObject.id == object_id,
                InventoryObject.object_type == object_type,
                InventoryObject.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Inventory object not found")
    return InventoryObjectRead.model_validate(row)


@router.get(
    "/providers", response_model=InventoryProviderConfigListResponse, responses=AUTH_ERROR_RESPONSES
)
async def list_provider_configs(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = False,
) -> InventoryProviderConfigListResponse:
    """List configured inventory providers, excluding deleted providers by default."""
    query = (
        select(InventoryProviderConfig)
        .where(org_filter(InventoryProviderConfig, org))
        .order_by(InventoryProviderConfig.created_at.desc())
    )
    if not include_deleted:
        query = query.where(InventoryProviderConfig.deleted_at.is_(None))
    rows = (await db.execute(query)).scalars().all()
    # One query for every provider's discovered types rather than one per row.
    served = await object_types_by_provider(db, [row.id for row in rows])
    return InventoryProviderConfigListResponse(
        items=[_serialize_provider_config(row, served.get(row.id, ())) for row in rows]
    )


@router.get(
    "/providers/{provider_id}",
    response_model=InventoryProviderConfigRead,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def get_provider_config(
    provider_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderConfigRead:
    """Get one inventory provider configuration by provider id."""
    row = await _get_provider_config_in_org(db, provider_id, org)
    return _serialize_provider_config(
        row, sorted(await object_types_for_provider(db, provider_id=row.id))
    )


@router.post(
    "/providers", response_model=InventoryProviderConfigRead, responses=PROVIDER_CREATE_RESPONSES
)
async def create_provider_config(
    request: InventoryProviderConfigCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderConfigRead:
    """Create an inventory provider configuration with validated, redacted config output."""
    actor_sub, actor_username = get_actor_info(principal)
    if request.provider_type == "local":
        raise HTTPException(
            status_code=400,
            detail="Local provider is built-in and cannot be created via API.",
        )
    if not is_known_provider_type(request.provider_type):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown inventory provider_type: {request.provider_type}",
        )
    if (reserved := reserved_provider_name_error(request.name)) is not None:
        raise HTTPException(status_code=400, detail=reserved)
    provider_id = derive_provider_id(request.provider_type, request.name, org.org_id)
    if (
        taken := await provider_name_taken_error(
            db, request.name, org.org_id, exclude_id=provider_id
        )
    ) is not None:
        raise HTTPException(status_code=409, detail=taken)
    normalized_config, _ = _validate_provider_config(
        request.provider_type, request.config, provider_id=provider_id
    )
    object_types = _object_types_or_400(request.provider_type, request.object_types)
    row = InventoryProviderConfig(
        id=provider_id,
        provider_type=request.provider_type,
        name=request.name,
        enabled=request.enabled,
        config=normalized_config,
        sync_interval_seconds=request.sync_interval_seconds,
        delta_sync_enabled=request.delta_sync_enabled,
        full_reconcile_interval_seconds=request.full_reconcile_interval_seconds,
        step_sync_enabled=request.step_sync_enabled,
        object_types=object_types,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(row)

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "id": provider_id,
            "provider_type": request.provider_type,
            "name": request.name,
            # The initial sync scope belongs in the record: without it an audit
            # reader cannot tell a provider created as "everything" from one
            # created already restricted.
            "object_types": object_types,
        },
        org_id=org.org_id,
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Inventory provider config conflict") from None

    await db.refresh(row)
    return _serialize_provider_config(
        row, sorted(await object_types_for_provider(db, provider_id=row.id))
    )


@router.patch(
    "/providers/{provider_id}",
    response_model=InventoryProviderConfigRead,
    responses=PROVIDER_UPDATE_RESPONSES,
)
async def update_provider_config(
    provider_id: str,
    request: InventoryProviderConfigUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderConfigRead:
    """Update an inventory provider configuration and invalidate its preview cache."""
    row = await _get_provider_config_in_org(db, provider_id, org)

    await db.execute(
        select(InventoryProviderConfig.id)
        .where(InventoryProviderConfig.id == provider_id)
        .with_for_update()
    )
    await db.refresh(row)

    actor_sub, actor_username = get_actor_info(principal)
    before = {
        "enabled": row.enabled,
        "config_version": row.config_version,
        "object_types": row.object_types,
        "step_sync_enabled": row.step_sync_enabled,
    }
    changed = False
    force_full_read = False
    # Who may start a sync is not what a sync reads, so it leaves config_version
    # and the schedule alone; the change is still stamped and audited.
    step_sync_changed = (
        request.step_sync_enabled is not None and request.step_sync_enabled != row.step_sync_enabled
    )
    if step_sync_changed:
        row.step_sync_enabled = bool(request.step_sync_enabled)
    if request.enabled is not None and request.enabled != row.enabled:
        row.enabled = request.enabled
        changed = True

    if request.config is not None:
        merged_config = _merge_provider_config_update(row.config, request.config)
        normalized_config, _ = _validate_provider_config(
            row.provider_type, merged_config, provider_id=provider_id
        )
        row.config = normalized_config
        changed = True
        # Filters such as device_query/object_queries define which records exist in this
        # provider's scope. Reusing a marker after that scope changes can skip older
        # records that have only just entered it.
        force_full_read = True

    if (
        request.sync_interval_seconds is not None
        and request.sync_interval_seconds != row.sync_interval_seconds
    ):
        row.sync_interval_seconds = request.sync_interval_seconds
        # Force re-evaluation by the scheduler on next tick.
        row.next_sync_at = None
        changed = True

    if (
        request.delta_sync_enabled is not None
        and request.delta_sync_enabled != row.delta_sync_enabled
    ):
        row.delta_sync_enabled = request.delta_sync_enabled
        if not request.delta_sync_enabled:
            # Switching it off has to take effect now rather than once the recorded
            # markers happen to expire, so what was recorded goes with it. Forgetting a
            # watermark can only ever cost a slower sync.
            await forget_watermarks(db, provider_id=provider_id)
        row.next_sync_at = None
        changed = True

    if (
        request.full_reconcile_interval_seconds is not None
        and request.full_reconcile_interval_seconds != row.full_reconcile_interval_seconds
    ):
        row.full_reconcile_interval_seconds = request.full_reconcile_interval_seconds
        row.next_sync_at = None
        changed = True
    if "object_types" in request.model_fields_set:
        # An update is for a provider that exists, so what it discovered is known and a
        # family only this instance serves can be ticked. On create there is nothing to
        # ask yet, which is why choosing families is a second step.
        object_types = _object_types_or_400(
            row.provider_type,
            request.object_types,
            discovered=await object_types_for_provider(db, provider_id=row.id),
        )
        if object_types != row.object_types:
            row.object_types = object_types
            # The next sync applies the selection: deselected types go stale then.
            row.next_sync_at = None
            changed = True
            # A deselected family keeps its watermark while its rows go stale. If it is
            # selected again, the first pass must read everything so unchanged rows are
            # restored too, not only records changed since the old marker.
            force_full_read = True
    if force_full_read:
        await forget_watermarks(db, provider_id=provider_id)

    if changed:
        row.config_version = row.config_version + 1
        row.next_sync_at = None
    if changed or step_sync_changed:
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before,
        after_state={
            "enabled": row.enabled,
            "config_version": row.config_version,
            "object_types": row.object_types,
            "step_sync_enabled": row.step_sync_enabled,
        },
        org_id=org.org_id,
    )
    await db.commit()
    await db.refresh(row)
    get_preview_cache().invalidate_provider(provider_id)
    return _serialize_provider_config(
        row, sorted(await object_types_for_provider(db, provider_id=row.id))
    )


@router.delete("/providers/{provider_id}", status_code=204, responses=PROVIDER_ACTION_RESPONSES)
async def delete_provider_config(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete an inventory provider configuration and disable future queries."""
    row = await _get_provider_config_in_org(db, provider_id, org)

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(row, INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS)
    row.enabled = False
    row.deleted_at = datetime.now(UTC)
    row.deleted_by = actor_sub
    row.updated_at = datetime.now(UTC)
    row.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(row, INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS),
        entity=row,
    )
    await db.commit()

    get_preview_cache().invalidate_provider(provider_id)
    return None


@router.post(
    "/providers/{provider_id}/restore",
    response_model=InventoryProviderConfigRead,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def restore_provider_config(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderConfigRead:
    """Restore a soft-deleted inventory provider configuration."""
    row = await _get_provider_config_in_org(db, provider_id, org, include_deleted=True)
    if row.deleted_at is None:
        raise HTTPException(status_code=400, detail="Provider config is not deleted")

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(row, INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS)

    row.deleted_at = None
    row.deleted_by = None
    row.updated_at = datetime.now(UTC)
    row.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(row, INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    await db.commit()
    await db.refresh(row)

    get_preview_cache().invalidate_provider(provider_id)
    return _serialize_provider_config(
        row, sorted(await object_types_for_provider(db, provider_id=row.id))
    )


@router.delete(
    "/providers/{provider_id}/permanent",
    status_code=204,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def permanent_delete_provider_config(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted inventory provider configuration."""
    row = await _get_provider_config_in_org(db, provider_id, org, include_deleted=True)
    if row.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Provider config must be soft-deleted first. Use DELETE /providers/{id}.",
        )

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(row, INVENTORY_PROVIDER_CONFIG_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        org_id=org.org_id,
    )

    await db.delete(row)
    await db.commit()

    get_preview_cache().invalidate_provider(provider_id)
    return None


@router.post(
    "/providers/{provider_id}/purge-inventory",
    response_model=InventoryProviderInventoryPurgeResponse,
    responses=PROVIDER_PURGE_RESPONSES,
)
async def purge_provider_inventory(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderInventoryPurgeResponse:
    """Purge imported inventory rows for a soft-deleted or orphaned provider id.

    Scoped to the active org: the config pre-check, the reference counts, and the
    bulk deletes all filter on ``org_id`` so a platform admin operating in one
    org can never purge another org's inventory by guessing its provider id.
    """
    if provider_id == "local":
        raise HTTPException(
            status_code=400, detail="Local inventory cannot be purged by provider id"
        )

    config = (
        await db.execute(
            select(InventoryProviderConfig).where(
                InventoryProviderConfig.id == provider_id,
                org_filter(InventoryProviderConfig, org),
            )
        )
    ).scalar_one_or_none()
    if config is not None and config.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Provider config must be soft-deleted before imported inventory can be purged.",
        )

    summary = await _count_provider_inventory(db, provider_id, org)
    if not summary.provider_exists and summary.total_count == 0 and summary.sync_history_count == 0:
        raise HTTPException(status_code=404, detail="Provider inventory not found")

    provider_site_ids = select(Site.id).where(
        Site.provider_id == provider_id, org_filter(Site, org)
    )
    local_device_refs = int(
        await db.scalar(
            select(func.count())
            .select_from(Device)
            .where(
                Device.provider_id != provider_id,
                Device.site_id.in_(provider_site_ids),
                org_filter(Device, org),
            )
        )
        or 0
    )
    local_site_refs = int(
        await db.scalar(
            select(func.count())
            .select_from(Site)
            .where(
                Site.provider_id != provider_id,
                Site.parent_id.in_(provider_site_ids),
                org_filter(Site, org),
            )
        )
        or 0
    )
    if local_device_refs or local_site_refs:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot purge provider inventory while other inventory rows reference provider "
                f"sites ({local_device_refs} devices, {local_site_refs} sites)."
            ),
        )

    actor_sub, actor_username = get_actor_info(principal)
    purged_at = datetime.now(UTC)
    before_state = summary.model_dump()

    await forget_watermarks(db, provider_id=provider_id)
    await db.execute(
        delete(Device).where(Device.provider_id == provider_id, org_filter(Device, org))
    )
    await db.execute(
        delete(InventoryObject).where(
            InventoryObject.provider_id == provider_id, org_filter(InventoryObject, org)
        )
    )
    await db.execute(
        update(Site)
        .where(Site.provider_id == provider_id, org_filter(Site, org))
        .values(parent_id=None)
    )
    await db.execute(delete(Site).where(Site.provider_id == provider_id, org_filter(Site, org)))
    await db.execute(
        delete(InventorySyncHistory).where(
            InventorySyncHistory.provider_config_id == provider_id,
            org_filter(InventorySyncHistory, org),
        )
    )

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.PURGE,
        outcome="success",
        resource_type="inventory_provider_inventory",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state={"purged_at": purged_at.isoformat()},
        org_id=org.org_id,
    )
    await db.commit()

    get_preview_cache().invalidate_provider(provider_id)
    return InventoryProviderInventoryPurgeResponse(**before_state, purged_at=purged_at)


@router.post(
    "/providers/{provider_id}/test-connection",
    response_model=InventoryProviderTestResponse,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def test_provider_connection(
    provider_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderTestResponse:
    """Test connectivity for an inventory provider without exposing sensitive config."""
    started = time.perf_counter()
    row = await _get_provider_config_in_org(db, provider_id, org)

    try:
        provider = await get_provider(db, provider_id, require_enabled=False)
        context = ProviderCallContext(
            provider_id=provider_id,
            operation="test_connection",
            config_version=int(getattr(row, "config_version", 1) or 1),
        )
        result = await provider.test_connection(context=context)
    except InventoryProviderError as exc:
        row.last_tested_at = datetime.now(UTC)
        row.last_test_ok = False
        row.last_test_error = exc.envelope.message
        await db.commit()
        return InventoryProviderTestResponse(
            ok=False,
            provider_id=provider_id,
            provider_type=row.provider_type,
            latency_ms=int((time.perf_counter() - started) * 1000),
            message=exc.envelope.message,
            error=exc.envelope.to_dict(),
            safe_details=exc.envelope.safe_details,
        )

    row.last_tested_at = datetime.now(UTC)
    row.last_test_ok = bool(result.ok)
    row.last_test_error = None if result.ok else (result.message or "Connection test failed")
    await db.commit()
    return InventoryProviderTestResponse(
        ok=bool(result.ok),
        provider_id=provider_id,
        provider_type=row.provider_type,
        latency_ms=int((time.perf_counter() - started) * 1000),
        message=result.message,
        safe_details=result.safe_details,
    )


@router.post(
    "/providers/{provider_id}/discover",
    response_model=InventoryProviderDiscoveryResponse,
    responses=PROVIDER_DISCOVER_RESPONSES,
)
async def discover_provider(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderDiscoveryResponse:
    """Ask a provider what its own instance serves, and store the answer.

    The object types in the registry belong to a provider *type*. A NetBox with plugins
    installed serves models its plugin never knew about, and only that instance can say
    so; this is how it is asked.

    Under ``inventory_provider:manage`` rather than the lighter ``:test``: it does reach
    the external system like a connection test, but unlike one it changes what this
    provider may go on to sync.
    """
    row = await _get_provider_config_in_org(db, provider_id, org)
    try:
        outcome = await discover_provider_object_types(db, provider_id=provider_id)
    except ProviderDoesNotDiscoverError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Provider type '{row.provider_type}' cannot describe its instance",
        ) from exc
    except InventoryProviderError as exc:
        raise HTTPException(status_code=502, detail=exc.envelope.message) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.discovered",
        action="discover",
        outcome="success",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        # Both sides, because a discovery replaces the stored set rather than adding to
        # it: the delta says what moved, and the two object-type lists say what the
        # entry moved between, so one entry answers "what did this provider serve
        # before, and after?" without replaying every earlier discovery.
        before_state={
            "source_version": outcome.previous_source_version,
            "object_types": list(outcome.previous),
        },
        after_state={
            "source_version": outcome.source_version,
            "object_types": sorted([*outcome.added, *outcome.updated, *outcome.unchanged]),
            "added": list(outcome.added),
            "updated": list(outcome.updated),
            "unchanged": list(outcome.unchanged),
            "removed": list(outcome.removed),
        },
        org_id=org.org_id,
    )
    await db.commit()
    return InventoryProviderDiscoveryResponse(
        provider_id=provider_id,
        source_version=outcome.source_version,
        added=list(outcome.added),
        updated=list(outcome.updated),
        unchanged=list(outcome.unchanged),
        removed=list(outcome.removed),
        warnings=list(outcome.warnings),
        projection_plan=InventoryProjectionPlan(
            entries=[
                InventoryProjectionPlanEntry(
                    object_type=entry.object_type,
                    target=entry.target,
                    external_id_prefix=entry.external_id_prefix,
                    source_objects=entry.source_objects,
                    projects=entry.projects,
                    skipped=entry.skipped,
                )
                for entry in outcome.projection_plan.entries
            ],
            targets=[
                InventoryProjectionPlanTarget(
                    target=target.target,
                    existing=target.existing,
                    kept=target.kept,
                    superseded=target.superseded,
                    created=target.created,
                )
                for target in outcome.projection_plan.targets
            ],
        ),
    )


@router.post(
    "/providers/{provider_id}/sync",
    response_model=InventoryProviderSyncTriggerResponse,
    responses=PROVIDER_SYNC_RESPONSES,
)
async def trigger_provider_sync(
    provider_id: str,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryProviderSyncTriggerResponse:
    """Run a full inventory provider sync now (manual trigger).

    The provider is resolved in the active org first, like every sibling
    route: the sync claim is a Core UPDATE keyed on the provider id alone, and
    default-org ids are the guessable ``{type}:{name}`` form, so without this
    an admin bound to one organization could start (and be rate-limited by)
    another organization's sync, and the audit row would land in the caller's
    org rather than the provider's.
    """
    row = await _get_provider_config_in_org(db, provider_id, org)
    if not row.enabled:
        raise HTTPException(
            status_code=409, detail="Provider is disabled; enable it before syncing"
        )
    try:
        result = await run_provider_sync(db, provider_id=provider_id, trigger_source="manual")
    except SyncProviderDisabledError as exc:
        raise HTTPException(
            status_code=409, detail="Provider is disabled; enable it before syncing"
        ) from exc
    except SyncProviderNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Provider config not found") from exc
    except SyncConflictError as exc:
        raise HTTPException(status_code=409, detail="Sync already in progress") from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.synced",
        action="sync",
        outcome="success" if result.status == "ok" else "failure",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "status": result.status,
            "items_added": result.counts.items_added,
            "items_updated": result.counts.items_updated,
            "items_stale": result.counts.items_stale,
            "items_restored": result.counts.items_restored,
            "sites_added": result.counts.sites_added,
            "sites_updated": result.counts.sites_updated,
            "sites_stale": result.counts.sites_stale,
            "sites_restored": result.counts.sites_restored,
            "devices_maintenance_changed": result.counts.devices_maintenance_changed,
            "devices_maintenance_by_state": result.counts.devices_maintenance_by_state,
            "duration_ms": result.duration_ms,
            "error": result.error_message,
        },
        org_id=org.org_id,
    )
    await db.commit()
    get_preview_cache().invalidate_provider(provider_id)
    return InventoryProviderSyncTriggerResponse(
        history_id=UUID(result.history_id),
        provider_id=provider_id,
        status=result.status,
        started_at=result.started_at,
        finished_at=result.finished_at,
        duration_ms=result.duration_ms,
        items_added=result.counts.items_added,
        items_updated=result.counts.items_updated,
        items_unchanged=result.counts.items_unchanged,
        items_stale=result.counts.items_stale,
        items_restored=result.counts.items_restored,
        sites_added=result.counts.sites_added,
        sites_updated=result.counts.sites_updated,
        sites_stale=result.counts.sites_stale,
        sites_restored=result.counts.sites_restored,
        error_message=result.error_message,
        error_detail=result.error_detail,
    )


@router.get(
    "/providers/{provider_id}/sync-history",
    response_model=InventoryProviderSyncHistoryResponse,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def list_provider_sync_history(
    provider_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
) -> InventoryProviderSyncHistoryResponse:
    """Return the most recent sync history rows for a provider.

    Soft-deleted providers keep their sync history and are served here too.
    """
    # The history rows record what this provider did, so they outlive it.
    # Everything that acts on a provider keeps the strict default.
    await _get_provider_config_in_org(db, provider_id, org, include_deleted=True)

    rows = (
        (
            await db.execute(
                select(InventorySyncHistory)
                .where(InventorySyncHistory.provider_config_id == provider_id)
                .order_by(InventorySyncHistory.started_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return InventoryProviderSyncHistoryResponse(
        items=[InventorySyncHistoryItem.model_validate(row) for row in rows]
    )


async def _reference_target(
    db: AsyncSession, *, object_type: str, object_id: UUID, org: OrgContext
) -> InventoryObject:
    target = (
        await db.execute(
            select(InventoryObject).where(
                InventoryObject.id == object_id,
                InventoryObject.object_type == object_type,
                InventoryObject.deleted_at.is_(None),
                org_read_filter(InventoryObject, org),
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="Inventory object not found")
    return target


@router.get(
    "/objects/{object_type}/{object_id}/referenced-by",
    response_model=InventoryReferencedBy,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def get_inventory_object_referenced_by(
    object_type: str,
    object_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> InventoryReferencedBy:
    """Count the objects that point at this one, by their type and relationship.

    The reverse of ``relationships``: a tenant's devices, a site's prefixes. Only
    active objects of the same provider count. Read one group with
    ``GET /inventory/objects/{object_type}/{object_id}/referenced-by/{source_object_type}``.
    """
    target = await _reference_target(db, object_type=object_type, object_id=object_id, org=org)
    groups, total = await referenced_by_groups(db, target)
    return InventoryReferencedBy(
        groups=[
            InventoryReferenceGroup(object_type=group.object_type, rel=group.rel, count=group.count)
            for group in groups
        ],
        total=total,
    )


@router.get(
    "/objects/{object_type}/{object_id}/referenced-by/{source_object_type}",
    response_model=InventoryReferencingListResponse,
    responses=PROVIDER_ACTION_RESPONSES,
)
async def list_inventory_object_referenced_by(
    object_type: str,
    object_id: UUID,
    source_object_type: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    rel: Annotated[
        str | None, Query(description="Only objects pointing here through this relationship")
    ] = None,
    page: Annotated[int, Query(ge=1, description="Page number (1-based)")] = 1,
    per_page: Annotated[int, Query(ge=1, le=500, description="Items per page")] = 25,
) -> InventoryReferencingListResponse:
    """One page, by name, of the ``source_object_type`` objects pointing at this one.

    Each item names the device or site projected from it, so a list of a tenant's
    devices links to the device pages.
    """
    target = await _reference_target(db, object_type=object_type, object_id=object_id, org=org)
    rel_name = rel.strip() if rel and rel.strip() else None
    rows, total = await referencing_page(
        db,
        target,
        object_type=source_object_type,
        rel=rel_name,
        page=page,
        per_page=per_page,
    )
    return InventoryReferencingListResponse(
        items=[
            InventoryReferencingObject.model_validate(
                {
                    **InventoryObjectRead.model_validate(item.row).model_dump(),
                    "device_id": item.device_id,
                    "site_id": item.site_id,
                }
            )
            for item in rows
        ],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=max(1, (total + per_page - 1) // per_page),
    )
