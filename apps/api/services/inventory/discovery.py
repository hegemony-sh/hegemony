# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Ask a configured provider what its own instance serves, and store the answer.

The object types in the registry belong to a provider *type*. These belong to one
configured instance, and exist because that is not always the same thing: a NetBox with
plugins installed serves models its plugin was never written to know about, every
instance has its own custom fields, and an older release does not serve everything a
newer one does.

Both halves of the answer are persisted. The platform renders and searches with the
``ObjectTypeSpec``; it hands the ``ObjectFieldMapping`` back to the provider when asking
for that family, because a provider instance is built fresh per operation (see
``registry.get_provider``) and cannot remember what it discovered.

NetBox API schemas are shared for one day across connections to the same instance.
Each provider derives its own bindings and custom fields before reuse; explicit discovery
refreshes the shared schema immediately.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit import emit_audit_log
from apps.api.audit_context import system_audit_context
from apps.api.models import (
    InventoryDiscoveredObjectType,
    InventoryObject,
    InventoryProviderConfig,
    Organization,
)
from apps.api.tenancy import OrgContext
from apps.api.tenancy_orm import org_read_filter
from hegemony_inventory_sdk import (
    Capability,
    DiscoveryResult,
    InventoryProvider,
    ObjectFieldMapping,
    ObjectTypeRelationshipSpec,
    ObjectTypeSpec,
    ObjectTypeUIHints,
    ProjectionBinding,
    ProviderCallContext,
    ProviderErrorCode,
    RelationshipMapping,
)

from .errors import InventoryProviderError, ProviderErrorEnvelope
from .object_store import mark_object_types_stale
from .projection import ProjectionPlan, plan_bound_families, stale_removed_bindings
from .registry import get_provider, get_provider_type_info, list_object_types
from .watermarks import forget_watermarks

__all__ = [
    "DiscoveryOutcome",
    "ProjectionPlan",
    "available_object_type",
    "available_object_types",
    "binding_from_json",
    "binding_to_json",
    "provider_bindings",
    "ProviderDoesNotDiscoverError",
    "discover_provider_object_types",
    "discovered_object_types",
    "mapping_to_json",
    "object_types_by_provider",
    "object_types_for_provider",
    "spec_to_json",
]


#: The actor an automatic adoption is recorded under. No person asked for it: a sync or
#: a provider page read found the shared schema newer than what this provider had
#: adopted, and adopted it.
SCHEMA_ADOPTION_ACTOR = "inventory-discovery"


class ProviderDoesNotDiscoverError(Exception):
    """The provider type cannot describe its instance, so there is nothing to ask for."""


@dataclass(frozen=True, slots=True)
class DiscoveryOutcome:
    """What one discovery run changed."""

    provider_id: str
    source_version: str | None
    added: tuple[str, ...]
    updated: tuple[str, ...]
    removed: tuple[str, ...]
    warnings: tuple[str, ...]
    unchanged: tuple[str, ...] = ()
    #: What was stored before this run, and the version that discovered it. The delta
    #: above says what moved; these two say what it moved *from*, which is what an
    #: auditor reading one entry needs and cannot reconstruct from the delta alone.
    previous: tuple[str, ...] = ()
    previous_source_version: str | None = None
    #: What projecting the bindings this run stored would do to the devices and sites
    #: tables, computed from the objects already held. Discovery stores bindings and the
    #: next scheduled sync starts projecting, so this is the only moment between "the
    #: platform learned what these families mean" and "the platform acted on it".
    projection_plan: ProjectionPlan = field(default_factory=ProjectionPlan)

    @property
    def total(self) -> int:
        """Object types this instance serves after the run."""
        return len(self.added) + len(self.updated) + len(self.unchanged)


def spec_to_json(spec: ObjectTypeSpec) -> dict[str, Any]:
    """An object-type spec as stored JSON.

    Written out field by field rather than by ``asdict`` so that adding a field to the
    SDK dataclass is a deliberate change here too: a spec that round-trips silently
    losing its new field would render wrong and never fail.
    """
    return {
        "id": spec.id,
        "display_name": spec.display_name,
        "plural": spec.plural,
        "description": spec.description,
        "group": spec.group,
        "field_schema": dict(spec.field_schema),
        "query_schema": dict(spec.query_schema),
        "identity_keys": list(spec.identity_keys),
        "relationships": [
            {
                "rel": relationship.rel,
                "target_object_type": relationship.target_object_type,
                "label": relationship.label,
                "many": relationship.many,
            }
            for relationship in spec.relationships
        ],
        "ui": {
            "icon": spec.ui.icon,
            "columns": list(spec.ui.columns),
            "detail_layout": list(spec.ui.detail_layout),
            "search_fields": list(spec.ui.search_fields),
            "default_sort": spec.ui.default_sort,
            "custom_component": spec.ui.custom_component,
        },
    }


def spec_from_json(payload: dict[str, Any]) -> ObjectTypeSpec:
    """Rebuild an object-type spec from stored JSON."""
    ui = payload.get("ui") or {}
    return ObjectTypeSpec(
        id=str(payload["id"]),
        display_name=str(payload.get("display_name") or payload["id"]),
        plural=payload.get("plural"),
        description=payload.get("description"),
        group=payload.get("group"),
        field_schema=payload.get("field_schema") or {},
        query_schema=payload.get("query_schema") or {},
        identity_keys=tuple(payload.get("identity_keys") or ()),
        relationships=tuple(
            ObjectTypeRelationshipSpec(
                rel=str(item["rel"]),
                target_object_type=str(item["target_object_type"]),
                label=item.get("label"),
                many=bool(item.get("many", False)),
            )
            for item in payload.get("relationships") or ()
        ),
        ui=ObjectTypeUIHints(
            icon=ui.get("icon"),
            columns=tuple(ui.get("columns") or ()),
            detail_layout=tuple(ui.get("detail_layout") or ()),
            search_fields=tuple(ui.get("search_fields") or ()),
            default_sort=ui.get("default_sort"),
            custom_component=ui.get("custom_component"),
        ),
    )


def mapping_to_json(mapping: ObjectFieldMapping) -> dict[str, Any]:
    """A record -> descriptor mapping as stored JSON."""
    return {
        "object_type": mapping.object_type,
        "identity": mapping.identity,
        "name_field": mapping.name_field,
        "field_map": dict(mapping.field_map),
        "display_name_field": mapping.display_name_field,
        "relationships": [
            {
                "rel": relationship.rel,
                "target_object_type": relationship.target_object_type,
                "source": relationship.source,
            }
            for relationship in mapping.relationships
        ],
        # Provider-private and stored verbatim: where this provider will look for the
        # family next time. The platform never reads inside it, but it has to survive
        # the round trip or a discovered family becomes unreadable on the next sync.
        "source": dict(mapping.source),
    }


_BINDING_FIELDS: tuple[str, ...] = (
    "target",
    "object_type",
    "name",
    "hostname",
    "hostname_fallbacks",
    "display_name",
    "mgmt_port",
    "default_mgmt_port",
    "device_hostname",
    "platform",
    "serial",
    "location",
    "site_edge",
    "parent_edge",
    "maintenance_state",
    "maintenance_state_map",
    "secret_refs",
    "access_flags",
    "default_access_config",
    "tags",
    "descriptive",
    "tag_list",
    "native_tags",
    "tag_prefix",
    "external_id_prefix",
    "transforms",
)


def _json_value(value: Any) -> Any:
    """Normalize SDK tuples and mappings to the shape JSON storage returns."""
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def binding_to_json(binding: ProjectionBinding) -> dict[str, Any]:
    """A projection binding as stored JSON.

    Field by field, like the spec and the mapping beside it: a field added to the SDK
    dataclass has to be added here too, deliberately, rather than arriving in storage
    because ``asdict`` found it.
    """
    return {name: _json_value(getattr(binding, name)) for name in _BINDING_FIELDS}


def binding_from_json(payload: dict[str, Any]) -> ProjectionBinding:
    """Rebuild a projection binding from stored JSON."""
    return ProjectionBinding(**{name: payload[name] for name in _BINDING_FIELDS if name in payload})


def mapping_from_json(payload: dict[str, Any]) -> ObjectFieldMapping:
    """Rebuild a record -> descriptor mapping from stored JSON."""
    return ObjectFieldMapping(
        object_type=str(payload["object_type"]),
        identity=str(payload["identity"]),
        name_field=str(payload["name_field"]),
        field_map=payload.get("field_map") or {},
        display_name_field=payload.get("display_name_field"),
        relationships=tuple(
            RelationshipMapping(
                rel=str(item["rel"]),
                target_object_type=str(item["target_object_type"]),
                source=str(item["source"]),
            )
            for item in payload.get("relationships") or ()
        ),
        source=payload.get("source") or {},
    )


async def provider_bindings(db: AsyncSession, *, provider_id: str) -> list[ProjectionBinding]:
    """Which of this provider's families become platform devices and sites.

    Empty for every provider that has not said, which is every provider that has never
    been asked and every provider whose shape is fixed. Those keep answering
    ``query_devices`` and ``list_sites`` themselves, exactly as before.
    """
    rows = (
        await db.execute(
            select(InventoryDiscoveredObjectType.binding)
            .where(
                InventoryDiscoveredObjectType.provider_config_id == provider_id,
                InventoryDiscoveredObjectType.binding.is_not(None),
            )
            .order_by(InventoryDiscoveredObjectType.object_type)
        )
    ).scalars()
    return [binding_from_json(payload) for payload in rows if payload]


async def discovered_object_types(
    db: AsyncSession, *, provider_id: str
) -> dict[str, tuple[ObjectTypeSpec, ObjectFieldMapping]]:
    """Everything one provider has discovered, keyed by object type."""
    rows = (
        await db.execute(
            select(InventoryDiscoveredObjectType)
            .where(InventoryDiscoveredObjectType.provider_config_id == provider_id)
            .order_by(InventoryDiscoveredObjectType.object_type)
        )
    ).scalars()
    return {
        row.object_type: (spec_from_json(row.spec), mapping_from_json(row.mapping)) for row in rows
    }


async def _drop_from_selection(
    db: AsyncSession, *, provider_id: str, removed: Sequence[str]
) -> None:
    """Take object types this instance no longer serves out of its stored selection.

    A selection is checked against what the provider offers, and a type that has just
    stopped being discovered has stopped being offered. Left in place it would be a
    stored value that fails its own validation: the next edit of this provider -- a
    changed interval, a rotated token -- resubmits the selection untouched and is
    rejected for naming a type nobody serves, with nothing on the form to say why.

    Only an explicit selection is touched. ``None`` means "everything this provider
    offers", which needs no correcting because it names nothing.

    Clearing ``next_sync_at`` is the same signal the update route sends when a selection
    changes: the rows of a type that is gone should be stale-marked on the next tick
    rather than waiting out the interval.
    """
    if not removed:
        return
    row = (
        await db.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == provider_id)
        )
    ).scalar_one_or_none()
    if row is None or row.object_types is None:
        return
    kept = [object_type for object_type in row.object_types if object_type not in set(removed)]
    if len(kept) == len(row.object_types):
        return
    row.object_types = kept
    row.next_sync_at = None


async def ensure_provider_discovery(
    db: AsyncSession,
    *,
    provider_id: str,
    provider: InventoryProvider | None = None,
    expected_config_version: int | None = None,
) -> int | None:
    """Adopt a shared schema and return the version validated under the discovery lock.

    A sync may adopt its own discovery changes, but must not adopt an unrelated
    configuration edit. Its claimed version is checked before discovery is persisted.
    No discovery means no replacement version for the caller's existing guard.

    An adoption that changes what this provider serves is a state change nobody asked
    for -- it bumps the config version, rewrites the object-type selection, stales the
    rows of a removed family and forgets watermarks -- so it is audited like the
    explicit discovery route, under a system actor. An adoption that finds nothing
    added, updated or removed changes nothing and records nothing.
    """
    from .schema_cache import SchemaCache, utc

    row = await db.get(InventoryProviderConfig, provider_id)
    if row is None or row.provider_type not in {"netbox", "git"}:
        return
    provider = provider or await get_provider(db, provider_id, require_enabled=False)
    key = getattr(provider, "discovery_cache_key", None)
    is_git = row.provider_type == "git"
    if not is_git and not isinstance(key, str):
        return
    if Capability.DISCOVER not in provider.capabilities:
        return
    cached = await SchemaCache(db).entry(key) if isinstance(key, str) else None
    if (
        not is_git
        and cached is not None
        and row.discovery_cache_key == key
        and row.discovery_config_version == row.config_version
        and row.discovery_checked_at
        and utc(row.discovery_checked_at) >= utc(cached.updated_at)
        and not (
            set(row.object_types or ())
            - await object_types_for_provider(db, provider_id=provider_id)
        )
    ):
        return
    outcome = await discover_provider_object_types(
        db,
        provider_id=provider_id,
        automatic=True,
        provider=provider,
        expected_config_version=expected_config_version,
    )
    if outcome.added or outcome.updated or outcome.removed:
        await emit_audit_log(
            db=db,
            event_type="entity.discovered",
            action="discover",
            outcome="success",
            resource_type="inventory_provider_config",
            resource_id=provider_id,
            entity=row,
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
            extra_details={
                "reason": "Git inventory schema refreshed" if is_git else "shared schema adopted",
                "schema_version": outcome.source_version,
                "previous_schema_version": outcome.previous_source_version,
                "discovery_cache_key": key,
            },
            context=system_audit_context(SCHEMA_ADOPTION_ACTOR),
        )
    await db.flush()
    # discover_provider_object_types holds the provider row lock until commit.
    return await db.scalar(
        select(InventoryProviderConfig.config_version).where(
            InventoryProviderConfig.id == provider_id
        )
    )


async def discover_provider_object_types(
    db: AsyncSession,
    *,
    provider_id: str,
    automatic: bool = False,
    provider: InventoryProvider | None = None,
    expected_config_version: int | None = None,
) -> DiscoveryOutcome:
    """Ask the provider what its instance serves and replace what was stored.

    Replace, not merge: the stored set is a description of one instance at one moment,
    so a family it no longer serves has to go, or a type an upgrade removed would stay
    selectable forever. That is also why a failed discovery changes nothing at all --
    the caller's transaction is left to roll back rather than half-applied.
    """
    initial_version = expected_config_version
    if initial_version is None:
        initial_version = await db.scalar(
            select(InventoryProviderConfig.config_version).where(
                InventoryProviderConfig.id == provider_id
            )
        )
    provider = provider or await get_provider(db, provider_id, require_enabled=False)
    if Capability.DISCOVER not in provider.capabilities:
        raise ProviderDoesNotDiscoverError(provider_id)

    result = await provider.discover(
        context=ProviderCallContext(
            provider_id=provider_id, operation="discover_cached" if automatic else "discover"
        )
    )
    _reject_unusable(provider_id, result)
    # The manifest namespace spans providers (including shared-org providers).
    # Serialize competing declarations in a stable order before provider-row locks.
    if db.get_bind().dialect.name == "postgresql":
        for type_id in sorted(spec.id for spec in result.object_types):
            key = int.from_bytes(
                hashlib.sha256(("inventory-type:" + type_id).encode()).digest()[:8],
                "big",
                signed=True,
            )
            await db.execute(select(func.pg_advisory_xact_lock(key)))

    # Serialize discoveries of one provider, and only of one provider. Two operators
    # asking at once would otherwise each read the same stored set, each delete only
    # what *their* answer lacked, and commit a union belonging to neither instance --
    # or collide on the primary key when both found the same new type. The lock is
    # taken after the provider call, never around it: holding a row lock across a
    # request to NetBox would block the second operator for as long as the first
    # instance takes to answer.
    current_version = await db.scalar(
        select(InventoryProviderConfig.config_version)
        .where(InventoryProviderConfig.id == provider_id)
        .with_for_update()
    )
    if current_version != initial_version:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_id.split(":", 1)[0],
                operation="discover",
                code=ProviderErrorCode.UNAVAILABLE,
                message="Provider configuration changed during discovery; retry with the current settings",
                retryable=True,
            )
        )

    await _reject_git_schema_conflicts(db, provider_id, result)

    existing = {
        row.object_type: row
        for row in (
            await db.execute(
                select(InventoryDiscoveredObjectType).where(
                    InventoryDiscoveredObjectType.provider_config_id == provider_id
                )
            )
        ).scalars()
    }
    previous_source_version = next(
        (row.source_version for row in existing.values() if row.source_version), None
    )
    discovered_at = datetime.now(UTC)
    bindings = {binding.object_type: binding for binding in result.bindings}
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    for spec in result.object_types:
        payload = {
            "spec": spec_to_json(spec),
            "mapping": mapping_to_json(result.mappings[spec.id]),
            "binding": (binding_to_json(bindings[spec.id]) if spec.id in bindings else None),
            "source_version": result.source_version,
        }
        row = existing.get(spec.id)
        if row is None:
            db.add(
                InventoryDiscoveredObjectType(
                    provider_config_id=provider_id,
                    object_type=spec.id,
                    discovered_at=discovered_at,
                    **payload,
                )
            )
            added.append(spec.id)
            continue
        if all(getattr(row, column) == value for column, value in payload.items()):
            unchanged.append(spec.id)
            continue
        row.discovered_at = discovered_at
        for column, value in payload.items():
            setattr(row, column, value)
        updated.append(spec.id)

    selection = await db.scalar(
        select(InventoryProviderConfig.object_types).where(
            InventoryProviderConfig.id == provider_id
        )
    )
    found = {spec.id for spec in result.object_types}
    declared = _declared_object_types(provider_id)
    checked_at = await db.scalar(
        select(InventoryProviderConfig.discovery_checked_at).where(
            InventoryProviderConfig.id == provider_id
        )
    )
    previous_served = effective_object_types(
        declared, set(existing), discovered=checked_at is not None or bool(existing)
    )
    served = effective_object_types(declared, found, discovered=True)
    availability_changed = previous_served != served
    active_types = set(
        (
            await db.execute(
                select(InventoryObject.object_type)
                .where(
                    InventoryObject.provider_id == provider_id,
                    InventoryObject.sync_status == "active",
                )
                .distinct()
            )
        ).scalars()
    )
    removed = tuple(
        sorted((set(existing) - found) | ((set(selection or ()) | active_types) - served))
    )
    if removed:
        await stale_removed_bindings(
            db,
            provider_id=provider_id,
            bindings=[
                binding_from_json(payload)
                for family in removed
                if family in existing
                if (payload := existing[family].binding)
            ],
        )
        await mark_object_types_stale(db, provider_id, set(removed), discovered_at)
        await db.execute(
            delete(InventoryDiscoveredObjectType).where(
                InventoryDiscoveredObjectType.provider_config_id == provider_id,
                InventoryDiscoveredObjectType.object_type.in_(removed),
            )
        )
        await _drop_from_selection(db, provider_id=provider_id, removed=removed)

    # First discovery can retire the catalogue fallback even when the result,
    # stored rows and explicit selection are all empty. Fence in-flight readers
    # of that old scope, but do not invalidate syncs for an unchanged rediscovery.
    if added or updated or removed or availability_changed:
        await db.execute(
            update(InventoryProviderConfig)
            .where(InventoryProviderConfig.id == provider_id)
            .values(config_version=InventoryProviderConfig.config_version + 1, next_sync_at=None)
        )

    # A mapping is part of the read semantics, not only presentation. A newly
    # discovered custom field or replacement mapping has to be applied to every stored
    # row once; resuming from the previous delta marker would update only records
    # changed after discovery and leave the rest in the old shape.
    await forget_watermarks(
        db,
        provider_id=provider_id,
        object_types={*added, *updated, *removed} | (previous_served - served),
    )

    await db.execute(
        update(InventoryProviderConfig)
        .where(InventoryProviderConfig.id == provider_id)
        .values(discovery_checked_at=discovered_at)
    )
    cache_key = getattr(provider, "discovery_cache_key", None)
    if isinstance(cache_key, str):
        await db.execute(
            update(InventoryProviderConfig)
            .where(InventoryProviderConfig.id == provider_id)
            .values(
                discovery_cache_key=cache_key,
                discovery_checked_at=datetime.now(UTC),
                discovery_config_version=InventoryProviderConfig.config_version,
            )
        )

    return DiscoveryOutcome(
        provider_id=provider_id,
        source_version=result.source_version,
        added=tuple(sorted(added)),
        updated=tuple(sorted(updated)),
        removed=removed,
        warnings=result.warnings,
        unchanged=tuple(sorted(unchanged)),
        previous=tuple(sorted(existing)),
        previous_source_version=previous_source_version,
        # Read-only, and computed against what this run just stored rather than what was
        # there before -- the operator is being told what the *new* bindings would do.
        # Only when someone asked: an automatic adoption (a sync, a provider page read)
        # discards the plan, and computing it reads every stored row of every bound
        # family under the provider row lock for nobody.
        projection_plan=(
            ProjectionPlan()
            if automatic
            else await plan_bound_families(db, provider_id=provider_id, bindings=result.bindings)
        ),
    )


async def _reject_git_schema_conflicts(
    db: AsyncSession, provider_id: str, result: DiscoveryResult
) -> None:
    """Declarative Git schemas must not silently overwrite another type's meaning.

    Existing non-Git sources retain their established schema-extension behavior.
    A shared type involving Git must have the same schema and presentation contract.
    """
    config = await db.get(InventoryProviderConfig, provider_id)
    if config is None:
        return
    incoming = {spec.id: spec for spec in result.object_types}
    if not incoming:
        return
    shared = await db.scalar(select(Organization.id).where(Organization.is_shared.is_(True)))
    # This checks schema compatibility, not objects. Explicit table predicates
    # include the shared schema during background syncs, where the ORM scope
    # intentionally excludes shared data. Publishing a shared declaration must
    # check every tenant declaration that will coexist with it.
    declarations = InventoryDiscoveredObjectType.__table__
    providers = InventoryProviderConfig.__table__
    visibility = (
        true()
        if config.org_id == shared
        else declarations.c.org_id.in_(
            [config.org_id, shared] if shared is not None else [config.org_id]
        )
    )
    rows = (
        await db.execute(
            select(declarations.c.spec, providers.c.provider_type)
            .select_from(
                declarations.join(providers, providers.c.id == declarations.c.provider_config_id)
            )
            .where(
                declarations.c.provider_config_id != provider_id,
                declarations.c.object_type.in_(incoming),
                visibility,
            )
        )
    ).all()
    candidates = [(spec_from_json(payload), kind) for payload, kind in rows]
    if config.provider_type == "git":
        candidates.extend(
            (spec, "registered") for spec in list_object_types() if spec.id in incoming
        )
    for existing, kind in candidates:
        if config.provider_type != "git" and kind != "git":
            continue
        candidate = incoming[existing.id]
        if spec_to_json(existing) != spec_to_json(candidate):
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=provider_id,
                    provider_type=config.provider_type,
                    operation="discover",
                    code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                    message=f"Object type {existing.id!r} conflicts with an existing schema; use a distinct type ID",
                )
            )


def _reject_unusable(provider_id: str, result: DiscoveryResult) -> None:
    """Refuse a result the platform could not serve, before any of it is stored.

    The SDK already pairs every spec with a mapping. What it cannot check is the
    platform's own rule: an object type is addressed in URLs, stored in provider configs
    and written into flow definitions, so an id the rest of the system cannot round-trip
    is worse stored than missing.
    """
    for spec in result.object_types:
        if not spec.id or not spec.id.strip() or spec.id != spec.id.strip():
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=provider_id,
                    provider_type="",
                    operation="discover",
                    code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                    message=f"Discovered object type id is not usable: {spec.id!r}",
                    retryable=False,
                )
            )


def _merged_spec(registered: ObjectTypeSpec, discovered: ObjectTypeSpec) -> ObjectTypeSpec:
    """One object type as both a registered plugin and a discovered instance describe it.

    Presentation comes from the registered side: a plugin's display name, grouping and
    column choice are editorial, and an instance has no opinion about them worth
    preferring. The schema is the union, because two instances of one provider type
    genuinely differ -- a 4.1 NetBox serves a prefix's ``site`` and a 4.3 serves its
    ``scope``, and the manifest has to describe both or a browse page drops a column for
    whichever half of the estate is on the other release. Each instance's own mapping
    still fills only what that instance serves.
    """
    properties: dict[str, Any] = {}
    for spec in (discovered, registered):
        declared = spec.field_schema.get("properties")
        if isinstance(declared, dict):
            properties.update(declared)
    required = tuple(
        dict.fromkeys(
            key
            for spec in (registered, discovered)
            for key in spec.field_schema.get("required", ())
            if isinstance(key, str)
        )
    )
    field_schema = {**discovered.field_schema, **registered.field_schema, "properties": properties}
    if required:
        field_schema["required"] = list(required)

    query_properties: dict[str, Any] = {}
    for spec in (registered, discovered):
        declared = spec.query_schema.get("properties")
        if isinstance(declared, dict):
            query_properties.update(declared)
    query_schema = (
        {
            **discovered.query_schema,
            **registered.query_schema,
            "type": "object",
            "properties": query_properties,
        }
        if query_properties
        else {}
    )

    relationships = list(registered.relationships)
    known_relationships = {
        (relationship.rel, relationship.target_object_type) for relationship in relationships
    }
    relationships.extend(
        relationship
        for relationship in discovered.relationships
        if (relationship.rel, relationship.target_object_type) not in known_relationships
    )
    identity_keys = tuple(dict.fromkeys((*registered.identity_keys, *discovered.identity_keys)))
    return replace(
        registered,
        field_schema=field_schema,
        query_schema=query_schema,
        identity_keys=identity_keys,
        relationships=tuple(relationships),
    )


async def available_object_types(
    db: AsyncSession,
    *,
    org: OrgContext | UUID,
    provider_id: str | None = None,
    provider_type: str | None = None,
) -> list[ObjectTypeSpec]:
    """Every object type the platform can render: registered, discovered, or both.

    An object type id is shared across providers of a type on purpose -- two NetBox
    providers both call it ``interface``, and the Objects page shows one type across all
    of them. So this is a union keyed by id rather than a list per provider, and a type
    that more than one instance discovered is merged rather than duplicated.

    Discovered rows are read for ``org`` only -- the caller's org plus the shared org,
    exactly as the object list routes read their rows -- so what one tenant's instance
    serves never shapes another tenant's manifest. The filter is explicit rather than
    left to the session guard, like every other read the object routes make.
    """
    provider_info = get_provider_type_info(provider_type) if provider_type is not None else None
    supported = (
        {
            str(getattr(resource, "value", resource))
            for resource in provider_info.supported_resources
        }
        if provider_info is not None
        else None
    )
    by_id = {
        spec.id: spec for spec in list_object_types() if supported is None or spec.id in supported
    }
    # A provider type on a create form has no instance and therefore no discovered
    # rows. Do not merge the organization's other instances into the schema it shows.
    if provider_type is not None and provider_id is None:
        return sorted(by_id.values(), key=lambda spec: spec.id)
    statement = select(InventoryDiscoveredObjectType.spec).where(
        org_read_filter(InventoryDiscoveredObjectType, org)
    )
    if provider_id is not None:
        statement = statement.where(InventoryDiscoveredObjectType.provider_config_id == provider_id)
    rows = (
        await db.execute(
            statement.order_by(
                InventoryDiscoveredObjectType.object_type,
                InventoryDiscoveredObjectType.provider_config_id,
            )
        )
    ).scalars()
    for payload in rows:
        spec = spec_from_json(payload)
        known = by_id.get(spec.id)
        by_id[spec.id] = _merged_spec(known, spec) if known is not None else spec
    if provider_id is not None:
        served = await object_types_for_provider(db, provider_id=provider_id)
        by_id = {key: spec for key, spec in by_id.items() if key in served}
    return sorted(by_id.values(), key=lambda spec: spec.id)


async def available_object_type(
    db: AsyncSession, *, org: OrgContext | UUID, object_type: str
) -> ObjectTypeSpec | None:
    """One effective manifest spec, including this org's discovered additions.

    Object list routes need the same registered-plus-discovered view as the manifest.
    Looking only in the process registry makes a discovered-only family visible in the
    navigation but impossible to open, and makes custom fields disappear from search,
    filtering, and sorting for a family that is also registered. Discovered rows are
    read for ``org`` only, as in :func:`available_object_types`.
    """
    known = next((spec for spec in list_object_types() if spec.id == object_type), None)
    rows = (
        await db.execute(
            select(InventoryDiscoveredObjectType.spec)
            .where(
                InventoryDiscoveredObjectType.object_type == object_type,
                org_read_filter(InventoryDiscoveredObjectType, org),
            )
            .order_by(InventoryDiscoveredObjectType.provider_config_id)
        )
    ).scalars()
    for payload in rows:
        discovered = spec_from_json(payload)
        known = _merged_spec(known, discovered) if known is not None else discovered
    return known


def effective_object_types(declared: set[str], found: set[str], *, discovered: bool) -> set[str]:
    """Use discovered families after success, retaining legacy device/site entry points."""
    if discovered:
        return found | (declared & {"device", "site"})
    return declared | found


async def object_types_by_provider(
    db: AsyncSession, provider_ids: Sequence[str]
) -> dict[str, list[str]]:
    """:func:`object_types_for_provider` for several providers, using batched queries.

    The list route renders every provider a tenant has, and asking per provider would be
    a query per row. The declared half comes from the registry, which is in memory.
    """
    if not provider_ids:
        return {}
    discovered: dict[str, set[str]] = {provider_id: set() for provider_id in provider_ids}
    rows = await db.execute(
        select(
            InventoryDiscoveredObjectType.provider_config_id,
            InventoryDiscoveredObjectType.object_type,
        ).where(InventoryDiscoveredObjectType.provider_config_id.in_(list(provider_ids)))
    )
    for provider_config_id, object_type in rows.tuples():
        discovered.setdefault(provider_config_id, set()).add(object_type)
    checked = set(
        (
            await db.execute(
                select(InventoryProviderConfig.id).where(
                    InventoryProviderConfig.id.in_(list(provider_ids)),
                    InventoryProviderConfig.discovery_checked_at.is_not(None),
                )
            )
        ).scalars()
    )
    return {
        provider_id: sorted(
            effective_object_types(
                _declared_object_types(provider_id),
                found,
                discovered=provider_id in checked or bool(found),
            )
        )
        for provider_id, found in discovered.items()
    }


def _declared_object_types(provider_id: str) -> set[str]:
    """What this provider's *type* says it serves, which is the same for every instance."""
    info = get_provider_type_info(provider_id.split(":", 1)[0])
    return {
        str(getattr(resource, "value", resource))
        for resource in (info.supported_resources if info is not None else ())
    }


async def object_types_for_provider(db: AsyncSession, *, provider_id: str) -> set[str]:
    """Instance availability after discovery, or catalogue fallback before discovery."""
    return set((await object_types_by_provider(db, [provider_id]))[provider_id])
