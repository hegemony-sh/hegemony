# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Devices and sites as a view of the objects a provider already stored.

A provider used to be asked for its devices and sites separately from everything else:
``query_devices`` and ``list_sites`` on one side, ``list_objects`` on the other. That is
two reads of the same source, keyed two ways, and keeping them agreeing is nobody's job.
It did not agree -- a NetBox device arrived with a nested site keyed by slug while
``list_sites`` emitted the same site keyed by its numeric id, so one NetBox site became
two platform rows and every device attached to the one with no parent link.

Projection removes the second read rather than reconciling it. A provider serves devices
and sites as object families like any other, says which is which with a
:class:`~hegemony_inventory_sdk.ProjectionBinding`, and this module writes the devices
and sites tables from the rows already stored. There is nothing left to disagree.

Three consequences worth stating, because each is a behaviour and not an implementation
detail:

* **The site hierarchy is real.** A NetBox site's parent is a region, and a region is a
  stored object with its own row and its own edge. Where the provider used to invent a
  synthetic ``region:`` site for each node, the node is now the projection of something
  that exists.
* **Local columns are never written here.** ``maintenance_state_override``,
  ``tags_local`` and the device overlay belong to the operator. Projection owns the
  provider-sourced columns and nothing else, which is the same boundary the provider
  path already had.
* **Staleness follows the object.** A projected row is written from an active object, so
  an object that goes stale stops being projected in the same pass that staled it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryObject, Site
from hegemony_inventory_sdk import (
    DeviceDescriptor,
    MaintenanceState,
    ProjectionBinding,
    SiteRef,
    apply_transforms,
)

from .errors import InventoryProviderError
from .materialization import DeviceMaterializationResult, materialize_device_descriptors
from .paging import key_pages
from .validation import validate_access_config

logger = logging.getLogger(__name__)

__all__ = ["ProjectionFamilyFailures", "ProjectionOutcome", "project_bound_families"]

#: How many failed external ids one family's outcome names. Enough to find the record
#: in the source; bounded so a provider with a thousand bad rows does not turn the sync
#: history into a dump of its inventory.
FAILED_EXTERNAL_ID_SAMPLE = 5


@dataclass(slots=True)
class ProjectionFamilyFailures:
    """Rows of one family that failed to project, and a sample of which ones."""

    count: int = 0
    #: The first :data:`FAILED_EXTERNAL_ID_SAMPLE` external ids, in read order. Never
    #: the attribute that failed: a credential value is exactly what must not land in
    #: a sync history row.
    external_ids: list[str] = field(default_factory=list)

    def add(self, external_id: str) -> None:
        """Count one more failed row, keeping its id while the sample has room."""
        self.count += 1
        if len(self.external_ids) < FAILED_EXTERNAL_ID_SAMPLE:
            self.external_ids.append(external_id)


@dataclass(slots=True)
class ProjectionOutcome:
    """What one projection pass wrote."""

    devices: int = 0
    sites: int = 0
    #: Rows that are intentionally not projectable, by object family: an object with no
    #: management address is not a device the platform can reach, and one it should not
    #: store as one. Counted and logged, never a failure -- a PDU without a primary IP is
    #: the source being accurate, not the sync going wrong.
    skipped: dict[str, int] = field(default_factory=dict)
    #: Rows that should have projected and could not, by object family: a credential
    #: reference the platform refuses. These are the sync's failures -- the row's
    #: existing device is left as it was, the family's checkpoint is withheld so the
    #: next pass retries it, and the run is reported as partial naming them.
    failed: dict[str, ProjectionFamilyFailures] = field(default_factory=dict)
    #: Device rows this pass marked stale because their object stopped being
    #: projectable -- it was listed, and listed without a management address.
    stale: int = 0
    result: DeviceMaterializationResult | None = None


def _read(attributes: Mapping[str, Any], path: str | None) -> Any:
    """Read a dotted ``path`` from a stored object's attributes; ``None`` if absent."""
    if not path:
        return None
    current: Any = attributes
    for segment in path.split("."):
        if not isinstance(current, Mapping):
            return None
        current = current.get(segment)
    return current


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _edge(row: InventoryObject, rel: str | None) -> tuple[str | None, str | None]:
    """This row's ``rel`` edge, as ``(target family, target external id)``.

    The family comes off the edge itself rather than from the edge's name. They coincide
    on every provider written so far -- a site's ``region`` edge reaches the ``region``
    family -- but nothing makes them, and reading the label instead would look up a
    prefix under a family that does not exist, silently key the target wrong, and leave
    a device pointing at a site row nobody stored.
    """
    if not rel:
        return None, None
    for edge in row.relationships or ():
        if isinstance(edge, Mapping) and edge.get("rel") == rel:
            return _text(edge.get("target_object_type")), _text(edge.get("target_external_id"))
    return None, None


def _field(binding: ProjectionBinding, attributes: Mapping[str, Any], name: str) -> str | None:
    """One projected column: read the path this binding names, then convert as it asks.

    The conversion is the provider's claim, not the platform's. A management address is
    the case that made this necessary -- NetBox states one as ``10.0.0.1/24``, which is
    the truth about the interface and useless to a transport -- and the platform used to
    encode that single NetBox fact in its own code, which was both wrong about whose
    knowledge it was and no help to the next field that needed something.

    ``name`` is the binding's field name rather than the path, because the transform is
    declared against the column being filled: the same stored attribute can feed two
    columns that want it differently.
    """
    value = _read(attributes, getattr(binding, name, None))
    chain = binding.transforms.get(name)
    return _text(apply_transforms(value, chain) if chain else value)


def _maintenance_state(binding: ProjectionBinding, row: InventoryObject) -> MaintenanceState | None:
    """The lifecycle state this row's source reports, mapped onto the platform's.

    ``None`` where the source says nothing this binding maps, which leaves the row's
    existing state alone -- the column is a local marker as well as a provider signal, so
    a sync must never clear a state an operator set.
    """
    value = _field(binding, row.attributes or {}, "maintenance_state")
    if value is None:
        return None
    mapped = binding.maintenance_state_map.get(value, binding.maintenance_state_map.get("*"))
    if mapped is None:
        return None
    try:
        return MaintenanceState(mapped)
    except ValueError:
        return None


def _site_ref(
    binding: ProjectionBinding,
    row: InventoryObject,
    provider_id: str,
    prefix_by_family: Mapping[str, str],
) -> SiteRef:
    attributes = row.attributes or {}
    family, parent = _edge(row, binding.parent_edge)
    # A parent in another family carries that family's prefix, which is how a site
    # reaches the region above it without the two colliding on one key. A family this
    # provider did not bind has no prefix of its own, so the row keeps this one's --
    # right for a family that nests within itself, which is the case that arises.
    parent_prefix = prefix_by_family.get(family or "", binding.external_id_prefix)
    return SiteRef(
        provider_id=provider_id,
        external_id=f"{binding.external_id_prefix}{row.external_id}",
        name=_field(binding, attributes, "name") or row.name,
        parent_external_id=f"{parent_prefix}{parent}" if parent is not None else None,
        location=_field(binding, attributes, "location"),
        tags={
            **_listed_tags(binding, attributes),
            **{
                key: value
                for key, path in binding.tags.items()
                if (value := _text(_read(attributes, path))) is not None
            },
        },
        descriptive={
            **dict(row.descriptive or {}),
            **{
                key: value
                for key, path in binding.descriptive.items()
                if (value := _text(_read(attributes, path))) is not None
            },
        },
    )


def _deep_copy_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    """A nested plain-dict copy, so one binding's defaults are never shared or mutated.

    ``access_config`` is built by writing into nested dicts. Handing out the binding's
    own mapping would let the first device edit the defaults every later device starts
    from -- the module-level-mutable-default bug, one indirection further away.
    """
    return {
        key: _deep_copy_mapping(item) if isinstance(item, Mapping) else item
        for key, item in value.items()
    }


def _native_tag_labels(
    binding: ProjectionBinding, attributes: Mapping[str, Any]
) -> tuple[str, ...]:
    """Return stable source tag labels without the platform filter prefix."""
    path = binding.native_tags or binding.tag_list
    listed = _read(attributes, path)
    if not isinstance(listed, list):
        return ()
    labels: list[str] = []
    for entry in listed:
        label = (
            _text(entry.get("slug")) or _text(entry.get("name"))
            if isinstance(entry, Mapping)
            else _text(entry)
        )
        if label is not None:
            labels.append(label)
    return tuple(dict.fromkeys(labels))


def _listed_tags(binding: ProjectionBinding, attributes: Mapping[str, Any]) -> dict[str, str]:
    """A source's own tag list, as the ``key=value`` map the platform filters on.

    A source models tags as a flat list of labels; device search and a run form's
    ``tag.*`` selector match on a map. So each entry becomes a key set to ``"true"``,
    under the binding's prefix, which is the shape those filters already expect and the
    shape the NetBox provider produced before it read devices as objects.

    An entry may be a bare label or a record; a record contributes its ``slug``, or its
    ``name`` where it has none. Anything else is skipped rather than stringified -- a
    dict rendered into a tag key is not a tag anyone can select on.
    """
    return {
        f"{binding.tag_prefix}{label}": "true" for label in _native_tag_labels(binding, attributes)
    }


def _device_descriptor(
    binding: ProjectionBinding,
    row: InventoryObject,
    provider_id: str,
    prefix_by_family: Mapping[str, str],
) -> DeviceDescriptor | None:
    """One stored object as a device, or ``None`` when it cannot be one.

    A device row needs a management address. An object without one is not a device the
    platform can do anything with -- nothing could connect to it -- so it is skipped and
    counted rather than stored as a device that no run can target.
    """
    attributes = row.attributes or {}
    name = _field(binding, attributes, "name") or row.name
    mgmt_host = _field(binding, attributes, "hostname")
    if mgmt_host is None:
        chain = binding.transforms.get("hostname")
        for path in binding.hostname_fallbacks:
            value = _read(attributes, path)
            mgmt_host = _text(apply_transforms(value, chain) if chain else value)
            if mgmt_host is not None:
                break
    if mgmt_host is None:
        return None
    site_family, site_external_id = _edge(row, binding.site_edge)
    site_prefix = prefix_by_family.get(site_family or "", "")
    # The provider's own defaults first, then what this record carries: a shared
    # transport setting is a property of the provider and a secret reference is a
    # property of the device, so the device is the one that wins.
    access_config: dict[str, Any] = _deep_copy_mapping(binding.default_access_config)
    for key, path in binding.secret_refs.items():
        reference = _text(_read(attributes, path))
        if reference is None:
            continue
        target = access_config
        *parents, leaf = key.split(".")
        for parent in parents:
            target = target.setdefault(parent, {})
        target[leaf] = reference
    # Booleans such as ssh.allow_legacy_ssh, taken exactly as the source stores
    # them: a record without the attribute leaves the flag unset, and a value
    # that is not a boolean reaches the validation below, which refuses it.
    # Reading text as a flag could turn weak SSH on for a device by accident.
    for key, path in binding.access_flags.items():
        flag = _read(attributes, path)
        if flag is None:
            continue
        target = access_config
        *parents, leaf = key.split(".")
        for parent in parents:
            target = target.setdefault(parent, {})
        target[leaf] = flag
    validated_access_config = validate_access_config(
        access_config,
        provider_id=provider_id,
        provider_type=provider_id.split(":", 1)[0],
        operation=f"project_objects:{row.object_type}",
        allow_raw_literals=False,
    )
    mgmt_port: int | None = None
    projected_port = _field(binding, attributes, "mgmt_port")
    if projected_port is not None:
        try:
            parsed_port = int(projected_port)
        except ValueError:
            parsed_port = 0
        if 1 <= parsed_port <= 65535:
            mgmt_port = parsed_port
    if mgmt_port is None:
        mgmt_port = binding.default_mgmt_port
    if mgmt_port is None:
        ssh = validated_access_config.get("ssh")
        configured_port = ssh.get("port") if isinstance(ssh, Mapping) else None
        if isinstance(configured_port, int) and not isinstance(configured_port, bool):
            mgmt_port = configured_port

    return DeviceDescriptor(
        provider_id=provider_id,
        external_id=row.external_id,
        name=name,
        mgmt_host=mgmt_host,
        hostname=_field(binding, attributes, "device_hostname") or name,
        display_name=_field(binding, attributes, "display_name") or row.display_name,
        mgmt_port=mgmt_port,
        platform=_field(binding, attributes, "platform"),
        attributes=dict(attributes),
        site=(
            SiteRef(
                provider_id=provider_id,
                external_id=f"{site_prefix}{site_external_id}",
                name=site_external_id,
            )
            if site_external_id is not None
            else None
        ),
        tags={
            **_listed_tags(binding, attributes),
            # A mapped field wins a key a source tag also produced: the mapping is the
            # plugin's editorial choice, the tag is whatever someone typed in NetBox.
            **{
                key: value
                for key, path in binding.tags.items()
                if (value := _text(_read(attributes, path))) is not None
            },
        },
        native_tags=_native_tag_labels(binding, attributes),
        access_config=validated_access_config,
        maintenance_state=_maintenance_state(binding, row),
        descriptive={
            **dict(row.descriptive or {}),
            **{
                key: value
                for key, path in binding.descriptive.items()
                if (value := _read(attributes, path)) is not None
            },
            **({"serial": serial} if (serial := _field(binding, attributes, "serial")) else {}),
        },
    )


async def _active_rows(
    db: AsyncSession,
    *,
    provider_id: str,
    object_type: str,
    external_ids: set[str] | None = None,
) -> Sequence[InventoryObject]:
    """This provider's live rows of one family, oldest id first for a stable order."""
    if external_ids is not None and not external_ids:
        return ()
    statement = select(InventoryObject).where(
        InventoryObject.provider_id == provider_id,
        InventoryObject.object_type == object_type,
        InventoryObject.sync_status == "active",
        InventoryObject.deleted_at.is_(None),
    )
    if external_ids is None:
        return (await db.execute(statement.order_by(InventoryObject.external_id))).scalars().all()
    rows: list[InventoryObject] = []
    for page in key_pages(sorted(external_ids)):
        rows.extend(
            (
                await db.execute(
                    statement.where(InventoryObject.external_id.in_(page)).order_by(
                        InventoryObject.external_id
                    )
                )
            )
            .scalars()
            .all()
        )
    return rows


async def mark_unbacked_sites_stale(
    db: AsyncSession, *, provider_id: str, bindings: Sequence[ProjectionBinding]
) -> int:
    """Reconcile each site's source independently of other families' full-read clocks."""
    sources = [
        select(InventoryObject.id)
        .where(
            InventoryObject.provider_id == provider_id,
            InventoryObject.object_type == binding.object_type,
            InventoryObject.sync_status == "active",
            InventoryObject.deleted_at.is_(None),
            *_object_is_site_source(binding.external_id_prefix),
        )
        .exists()
        for binding in bindings
        if binding.target == "site"
    ]
    if not sources:
        return 0
    result = await db.execute(
        update(Site)
        .where(Site.provider_id == provider_id, Site.sync_status == "active", ~or_(*sources))
        .values(sync_status="stale")
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def stale_removed_bindings(
    db: AsyncSession, *, provider_id: str, bindings: Sequence[ProjectionBinding]
) -> None:
    """Retire projected rows while a removed family's identity mapping is still known."""
    for binding in bindings:
        target = Device if binding.target == "device" else Site
        source = (
            select(InventoryObject.id)
            .where(
                InventoryObject.provider_id == provider_id,
                InventoryObject.object_type == binding.object_type,
                literal(binding.external_id_prefix) + InventoryObject.external_id
                == target.external_id,
            )
            .exists()
        )
        await db.execute(
            update(target)
            .where(target.provider_id == provider_id, target.sync_status == "active", source)
            .values(sync_status="stale")
            .execution_options(synchronize_session=False)
        )


async def project_bound_families(
    db: AsyncSession,
    *,
    provider_id: str,
    bindings: Sequence[ProjectionBinding],
    seen_at: datetime,
    object_external_ids: Mapping[str, set[str]] | None = None,
) -> ProjectionOutcome:
    """Write the devices and sites tables from the objects this provider already stored.

    Runs after the object families it reads from, and in one pass: sites and devices are
    materialised together because a device names its site, and splitting them is what let
    the two disagree in the first place.
    """
    outcome = ProjectionOutcome()
    if not bindings:
        return outcome

    site_bindings = [binding for binding in bindings if binding.target == "site"]
    device_binding = next((binding for binding in bindings if binding.target == "device"), None)

    # The prefix each bound family's rows are keyed under. An edge names the family it
    # reaches, and that family's prefix is what its target id has to carry, or the edge
    # cites a row nobody stored.
    prefix_by_family = {binding.object_type: binding.external_id_prefix for binding in bindings}

    device_rows: Sequence[InventoryObject] = ()
    if device_binding is not None:
        device_rows = await _active_rows(
            db,
            provider_id=provider_id,
            object_type=device_binding.object_type,
            external_ids=(
                object_external_ids.get(device_binding.object_type, set())
                if object_external_ids is not None
                else None
            ),
        )

    referenced_sites: dict[str, set[str]] = {}
    if device_binding is not None:
        for row in device_rows:
            site_family, site_external_id = _edge(row, device_binding.site_edge)
            if site_family is not None and site_external_id is not None:
                referenced_sites.setdefault(site_family, set()).add(site_external_id)

    sites: list[SiteRef] = []
    for binding in site_bindings:
        rows = await _active_rows(
            db,
            provider_id=provider_id,
            object_type=binding.object_type,
            external_ids=(
                {
                    *object_external_ids.get(binding.object_type, set()),
                    *referenced_sites.get(binding.object_type, set()),
                }
                if object_external_ids is not None
                else None
            ),
        )
        sites.extend(_site_ref(binding, row, provider_id, prefix_by_family) for row in rows)
    outcome.sites = len(sites)

    devices: list[DeviceDescriptor] = []
    # Every failed row, not the bounded sample the outcome carries: these are the
    # device rows the stale pass below must leave alone.
    failed_external_ids: list[str] = []
    skipped_external_ids: list[str] = []
    if device_binding is not None:
        for row in device_rows:
            try:
                descriptor = _device_descriptor(device_binding, row, provider_id, prefix_by_family)
            except InventoryProviderError as exc:
                # One record with a credential value the platform refuses must not
                # abort the projection of every other record this provider stored --
                # the object rows are already committed, so an abort here loses only
                # the devices, the sites, the stale pass and the checkpoint.
                outcome.failed.setdefault(
                    device_binding.object_type, ProjectionFamilyFailures()
                ).add(row.external_id)
                failed_external_ids.append(row.external_id)
                logger.warning(
                    "inventory_projection_row_failed",
                    extra={
                        "provider_id": provider_id,
                        "object_type": device_binding.object_type,
                        "external_id": row.external_id,
                        "code": exc.envelope.code.value,
                        "error_message": exc.envelope.message,
                    },
                )
                continue
            if descriptor is None:
                outcome.skipped[device_binding.object_type] = (
                    outcome.skipped.get(device_binding.object_type, 0) + 1
                )
                skipped_external_ids.append(row.external_id)
                continue
            devices.append(descriptor)
    outcome.devices = len(devices)

    if outcome.skipped:
        logger.info(
            "inventory_projection_skipped_rows",
            extra={"provider_id": provider_id, "skipped": outcome.skipped},
        )

    outcome.result = await materialize_device_descriptors(
        devices, db, sites=sites, provider_id=provider_id
    )
    if skipped_external_ids:
        # A device that lost its address is retired now rather than on the next full
        # pass. The pass has positive knowledge -- the source listed the record and
        # listed it without an address -- so this is not the absence-based staling a
        # delta read must never do, and waiting for the reconcile pass would leave a
        # row nothing can reach targetable for up to a day. Projecting it again is
        # what restores it, through the same touch every projected row gets.
        for page in key_pages(skipped_external_ids):
            result = await db.execute(
                update(Device)
                .where(
                    Device.provider_id == provider_id,
                    Device.external_id.in_(page),
                    Device.sync_status == "active",
                )
                .values(sync_status="stale")
                .execution_options(synchronize_session=False)
            )
            outcome.stale += int(getattr(result, "rowcount", 0) or 0)
    if failed_external_ids:
        # Seen but not updated. The source listed the record, so its device row is
        # not missing and must not go stale on the strength of a pass that could not
        # rewrite it; touching ``last_seen_at`` alone keeps it out of the stale pass
        # while leaving its content, and its ``sync_status``, exactly as the last
        # successful projection left them. A row that was already stale stays stale
        # until it projects again -- nothing here vouches for its content.
        for page in key_pages(failed_external_ids):
            await db.execute(
                update(Device)
                .where(Device.provider_id == provider_id, Device.external_id.in_(page))
                .values(last_seen_at=seen_at)
                .execution_options(synchronize_session=False)
            )
    # Keep the source identity rather than copying provider attributes into another
    # mutable JSON document. Delta refreshes then expose the same stored facts.
    if device_binding is not None:
        # A link outlives its object when the object is soft-deleted after the link
        # was made. The read path already treats such a source as absent; clearing
        # the link here keeps the stored state saying the same thing, so nothing
        # downstream has to know that a tombstone can be on the other end of it.
        tombstoned = (
            select(InventoryObject.id)
            .where(
                InventoryObject.id == Device.source_object_id,
                InventoryObject.deleted_at.is_not(None),
            )
            .correlate(Device)
            .exists()
        )
        await db.execute(
            update(Device)
            .where(
                Device.provider_id == provider_id,
                Device.source_object_id.is_not(None),
                tombstoned,
            )
            .values(source_object_id=None)
            .execution_options(synchronize_session=False)
        )
    if devices and device_binding is not None:
        source_id = (
            select(InventoryObject.id)
            .where(
                InventoryObject.provider_id == Device.provider_id,
                InventoryObject.org_id == Device.org_id,
                InventoryObject.external_id == Device.external_id,
                InventoryObject.object_type == device_binding.object_type,
                # Never a tombstone: a soft-deleted object is absent to projection.
                InventoryObject.deleted_at.is_(None),
            )
            .correlate(Device)
            .scalar_subquery()
        )
        await db.execute(
            update(Device)
            .where(
                Device.provider_id == provider_id,
                source_id.is_not(None),
                Device.source_object_id.is_distinct_from(source_id),
            )
            .values(source_object_id=source_id)
            .execution_options(synchronize_session=False)
        )
    if site_bindings:
        await _link_site_sources(db, provider_id=provider_id, bindings=site_bindings)
    return outcome


def _object_is_site_source(prefix: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Match a site keyed ``<prefix><object external id>`` to its object.

    The prefix is cut from the site's key rather than added to the object's id, so the
    object side stays a plain equality the ``(object_type, provider_id, external_id)``
    unique index answers; one lookup per site, not a scan of the family per site.
    """
    return (
        Site.external_id.startswith(prefix, autoescape=True),
        InventoryObject.external_id == func.substr(Site.external_id, len(prefix) + 1),
    )


async def _link_site_sources(
    db: AsyncSession, *, provider_id: str, bindings: Sequence[ProjectionBinding]
) -> None:
    """Point each projected site at the stored object it came from, as a device is.

    A site row is keyed ``<binding prefix><object external id>``, so the object is the
    one of a bound family whose prefixed id is the site's. A link whose object was
    soft-deleted is cleared, like a device's: a tombstone is absent to projection.
    """
    tombstoned = (
        select(InventoryObject.id)
        .where(
            InventoryObject.id == Site.source_object_id,
            InventoryObject.deleted_at.is_not(None),
        )
        .correlate(Site)
        .exists()
    )
    await db.execute(
        update(Site)
        .where(Site.provider_id == provider_id, Site.source_object_id.is_not(None), tombstoned)
        .values(source_object_id=None)
        .execution_options(synchronize_session=False)
    )
    for binding in bindings:
        source_id = (
            select(InventoryObject.id)
            .where(
                InventoryObject.provider_id == Site.provider_id,
                InventoryObject.org_id == Site.org_id,
                InventoryObject.object_type == binding.object_type,
                *_object_is_site_source(binding.external_id_prefix),
                InventoryObject.deleted_at.is_(None),
            )
            .correlate(Site)
            .scalar_subquery()
        )
        await db.execute(
            update(Site)
            .where(
                Site.provider_id == provider_id,
                source_id.is_not(None),
                Site.source_object_id.is_distinct_from(source_id),
            )
            .values(source_object_id=source_id)
            .execution_options(synchronize_session=False)
        )


@dataclass(frozen=True, slots=True)
class ProjectionPlanEntry:
    """What one binding would contribute, from the objects stored right now."""

    object_type: str
    target: Literal["device", "site"]
    external_id_prefix: str
    #: Live objects of this family the platform currently holds.
    source_objects: int
    #: How many of them would become a row.
    projects: int
    #: How many would not: a device needs a management address, and an object without
    #: one is not a device any run could reach. A row whose credential reference the
    #: platform refuses counts here too -- it would not become a device either.
    skipped: int


@dataclass(frozen=True, slots=True)
class ProjectionPlanTarget:
    """What projection would do to one of the platform's own tables."""

    target: Literal["device", "site"]
    #: Rows this provider owns in that table today.
    existing: int
    #: Existing rows a projected id matches, which are updated in place and keep their
    #: identity -- their id, and everything referring to it.
    kept: int
    #: Existing rows nothing projected matches. **This is the number that matters.**
    #: They are not deleted; the first sync after projection starts simply stops
    #: reporting them, so they go stale like any row whose source dropped it. A large
    #: number here means the estate is about to be replaced rather than re-keyed, which
    #: is exactly the thing worth seeing before it happens rather than after.
    superseded: int
    #: Projected ids with no existing row, which arrive as new.
    created: int


@dataclass(frozen=True, slots=True)
class ProjectionPlan:
    """What the next sync would do, computed without doing any of it.

    Built by running the *same* functions projection runs -- ``_site_ref`` and
    ``_device_descriptor`` -- against the objects already stored. A plan computed by
    separate code would be a second implementation of the rules, free to disagree with
    the one that acts, and a plan that can be wrong is worse than none.

    It describes this moment only. A family that has never synced has nothing stored to
    plan from, and says so by counting zero rather than by guessing.
    """

    entries: tuple[ProjectionPlanEntry, ...] = ()
    targets: tuple[ProjectionPlanTarget, ...] = ()

    @property
    def superseded(self) -> int:
        """Existing rows across both tables that nothing projected would match."""
        return sum(target.superseded for target in self.targets)


async def _owned_external_ids(
    db: AsyncSession, model: type[Device] | type[Site], provider_id: str
) -> set[str]:
    """The external ids this provider owns in one of the platform's own tables."""
    rows = (
        (
            await db.execute(
                select(model.external_id).where(
                    model.provider_id == provider_id,
                    model.external_id.is_not(None),
                    model.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return {row for row in rows if row}


async def plan_bound_families(
    db: AsyncSession,
    *,
    provider_id: str,
    bindings: Sequence[ProjectionBinding],
) -> ProjectionPlan:
    """What projecting these bindings would do to the devices and sites tables.

    Answers the question an operator actually has when discovery hands back a set of
    bindings: *what happens to what I already have?* Discovery stores the bindings and
    the next scheduled sync begins projecting, so without this the first visible sign of
    a binding keyed differently from the existing rows is an estate that went stale
    overnight.

    Reads only. Nothing here writes, and running it changes nothing about what the next
    sync will do.
    """
    if not bindings:
        return ProjectionPlan()

    prefix_by_family = {binding.object_type: binding.external_id_prefix for binding in bindings}
    entries: list[ProjectionPlanEntry] = []
    projected_ids: dict[str, set[str]] = {"device": set(), "site": set()}
    source_rows: dict[str, int] = {"device": 0, "site": 0}

    for binding in bindings:
        rows = await _active_rows(db, provider_id=provider_id, object_type=binding.object_type)
        source_rows[binding.target] += len(rows)
        projects = 0
        skipped = 0
        for row in rows:
            if binding.target == "site":
                projected_ids["site"].add(
                    _site_ref(binding, row, provider_id, prefix_by_family).external_id
                )
                projects += 1
                continue
            try:
                descriptor = _device_descriptor(binding, row, provider_id, prefix_by_family)
            except InventoryProviderError:
                # A row projection would refuse is a row that would not become a
                # device, which is the only thing a plan is asked. It is counted with
                # the unprojectable ones rather than aborting the plan for every other
                # row; the sync itself reports the failure by external id.
                skipped += 1
                continue
            if descriptor is None:
                skipped += 1
                continue
            if descriptor.external_id is not None:
                projected_ids["device"].add(descriptor.external_id)
            projects += 1
        entries.append(
            ProjectionPlanEntry(
                object_type=binding.object_type,
                target=binding.target,
                external_id_prefix=binding.external_id_prefix,
                source_objects=len(rows),
                projects=projects,
                skipped=skipped,
            )
        )

    targets: list[ProjectionPlanTarget] = []
    targets_and_models: tuple[tuple[Literal["device", "site"], type[Device] | type[Site]], ...] = (
        ("device", Device),
        ("site", Site),
    )
    for target, model in targets_and_models:
        if not any(binding.target == target for binding in bindings):
            # A table no binding writes is a table projection does not touch, and
            # reporting zeroes against it would read as "everything is about to go".
            continue
        existing = await _owned_external_ids(db, model, provider_id)
        planned = projected_ids[target]
        targets.append(
            ProjectionPlanTarget(
                target=target,
                existing=len(existing),
                kept=len(existing & planned),
                # Before the first object-family sync there is nothing to project from,
                # so an empty plan cannot prove that legacy rows are keyed differently.
                # Once at least one source row exists, absence is meaningful again.
                superseded=(len(existing - planned) if source_rows[target] > 0 else 0),
                created=len(planned - existing),
            )
        )

    return ProjectionPlan(entries=tuple(entries), targets=tuple(targets))
