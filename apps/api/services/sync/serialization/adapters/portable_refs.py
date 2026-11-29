# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Portable references to devices and repository files inside a flow definition.

In the database a flow names a device (a device-target field's default) or a
repository file (a step's ``file_ids``) by its id, which means nothing on
another instance or in another organization. On the wire the same reference
is a small mapping that names the object instead:

* a device: ``{"inventory": <inventory provider name>, "name": <device name>}``
  for a provider's device, ``{"name": <device name>}`` for a local one (no
  inventory means the built-in local inventory). Device names are unique only
  within one inventory, so the inventory is part of the name; provider names
  are unique within an organization whatever their type, and ``local`` is
  reserved, so the name alone tells inventories apart. A bare string is still
  read, as the device name alone, for bundles written before references
  carried the inventory.
* a file: ``{"repository": <repository name>, "path": <folder/filename>,
  "sha256": <content hash>}``. The hash lets an import warn when it finds a
  file of that name whose contents differ.

The export turns ids into references; an import turns them back, and reports
each reference it cannot resolve instead of dropping it without a word.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .....models import Device, FileRepository, InventoryProviderConfig, StoredFile
from .....tenancy import Unscoped, current_org_id

#: The inventory of devices added by hand, which belong to no provider.
LOCAL_INVENTORY = "local"

#: The key a step names repository files under (see the step SDK's
#: ``open_file_download``); the platform also refuses to delete a file a flow
#: lists there.
FILE_IDS_KEY = "file_ids"


def as_uuid(value: object) -> UUID | None:
    """``value`` as a UUID, or None when it is not one."""
    try:
        return UUID(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return None


# ── Devices ─────────────────────────────────────────────────────────────────


class DeviceRef(NamedTuple):
    """A device named by inventory and name.

    ``inventory`` is an inventory provider's name, :data:`LOCAL_INVENTORY`
    for the built-in local inventory, or None for a bare name from an older
    bundle, which matches by name alone.
    """

    inventory: str | None
    name: str

    @property
    def label(self) -> str:
        """How a message names the device: ``inventory/name``, or the name alone."""
        if self.inventory is None or self.inventory == LOCAL_INVENTORY:
            return self.name
        return f"{self.inventory}/{self.name}"

    def as_payload(self) -> dict[str, str] | str:
        """The wire form: the mapping (no inventory for a local device), or a bare name."""
        if self.inventory is None:
            return self.name
        if self.inventory == LOCAL_INVENTORY:
            return {"name": self.name}
        return {"inventory": self.inventory, "name": self.name}


def parse_device_ref(value: object) -> DeviceRef | None:
    """Read a device reference: an ``{inventory, name}`` mapping or a bare name.

    A mapping without ``inventory`` names a local device. One whose inventory
    is blank matches no device rather than falling back to the name alone,
    which only a bare name does.
    """
    if isinstance(value, DeviceRef):
        return value
    if isinstance(value, str):
        return DeviceRef(None, value.strip()) if value.strip() else None
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        name = mapping.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        if mapping.get("inventory") is None:
            return DeviceRef(LOCAL_INVENTORY, name.strip())
        return DeviceRef(_text(mapping.get("inventory")) or "", name.strip())
    return None


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _active_org() -> UUID | None:
    """The organization the request or import is bound to, or None when unbound."""
    active = current_org_id.get()
    return None if isinstance(active, Unscoped) else active


def _own_org(*models: Any) -> list[Any]:
    """Conditions confining ``models`` to the active organization.

    Interactive requests may also read the shared organization's rows (the
    shared-org read fallback widens every org-scoped query). A reference names
    an object of the organization the flow belongs to, so a same-named object
    the shared organization publishes must neither be exported as one nor
    make an import ambiguous.
    """
    org = _active_org()
    return [] if org is None else [model.org_id == org for model in models]


async def _inventory_names(db: AsyncSession, provider_ids: set[str]) -> dict[str, str]:
    """Map each device ``provider_id`` to its inventory's name."""
    names = {LOCAL_INVENTORY: LOCAL_INVENTORY} if LOCAL_INVENTORY in provider_ids else {}
    others = provider_ids - {LOCAL_INVENTORY}
    if others:
        rows = (
            await db.execute(
                select(InventoryProviderConfig.id, InventoryProviderConfig.name).where(
                    InventoryProviderConfig.id.in_(others),
                    *_own_org(InventoryProviderConfig),
                )
            )
        ).all()
        names.update({row.id: row.name for row in rows})
    return names


async def device_refs_by_id(db: AsyncSession, ids: Iterable[object]) -> dict[str, DeviceRef]:
    """Export: the reference for each id of a live device in the active org.

    A device whose provider config is gone is named by its ``provider_id``,
    which still tells one inventory from another.
    """
    uuids = {parsed for value in ids if (parsed := as_uuid(value)) is not None}
    if not uuids:
        return {}
    rows = (
        await db.execute(
            select(Device.id, Device.name, Device.provider_id).where(
                Device.id.in_(uuids), Device.deleted_at.is_(None), *_own_org(Device)
            )
        )
    ).all()
    names = await _inventory_names(db, {r.provider_id for r in rows})
    return {
        str(row.id): DeviceRef(names.get(row.provider_id, row.provider_id), row.name)
        for row in rows
    }


def _matches(ref: DeviceRef, provider_id: str, inventory_name: str | None) -> bool:
    """Whether a device of ``provider_id`` (its inventory ``inventory_name``) is in ``ref``'s."""
    if ref.inventory is None:
        return True
    if ref.inventory == LOCAL_INVENTORY:
        return provider_id == LOCAL_INVENTORY
    return provider_id != LOCAL_INVENTORY and ref.inventory in (inventory_name, provider_id)


#: The id a preview gives a local device its bundle adds, which has no row yet.
PLANNED_DEVICE_PREFIX = "planned:"


async def device_ids_by_ref(
    db: AsyncSession,
    refs: Iterable[DeviceRef],
    *,
    planned_local: set[str] | None = None,
) -> dict[DeviceRef, str]:
    """Import: the id of the one live device each reference names, in the active org.

    A reference with an inventory matches only devices of that inventory: the
    built-in local one, or the provider of that name. A bare name matches by
    name alone. A reference that matches no device, or more than one, is left
    out: the caller reports it.

    ``planned_local`` names local devices a preview's bundle adds: they count
    as candidates too (a placeholder id), so a bare name is ambiguous in the
    preview exactly when it will be in the import.
    """
    wanted = set(refs)
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(Device.id, Device.name, Device.provider_id).where(
                Device.name.in_({ref.name for ref in wanted}),
                Device.deleted_at.is_(None),
                *_own_org(Device),
            )
        )
    ).all()
    inventories = await _inventory_names(db, {r.provider_id for r in rows})
    candidates = [(str(row.id), row.name, row.provider_id) for row in rows]
    live_local = {row.name for row in rows if row.provider_id == LOCAL_INVENTORY}
    # A planned device already here locally is that device, updated.
    candidates.extend(
        (f"{PLANNED_DEVICE_PREFIX}{name}", name, LOCAL_INVENTORY)
        for name in (planned_local or set()) - live_local
    )
    resolved: dict[DeviceRef, str] = {}
    for ref in wanted:
        matches = [
            device_id
            for device_id, name, provider_id in candidates
            if name == ref.name and _matches(ref, provider_id, inventories.get(provider_id))
        ]
        if len(matches) == 1:
            resolved[ref] = matches[0]
    return resolved


# ── Repository files ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FileRef:
    """A repository file named by repository and path, with its content hash."""

    repository: str
    path: str
    sha256: str | None = None

    @property
    def label(self) -> str:
        """How a message names the file: ``repository:path``."""
        return f"{self.repository}:{self.path}"

    def as_payload(self) -> dict[str, str]:
        """The wire form."""
        payload = {"repository": self.repository, "path": self.path}
        if self.sha256:
            payload["sha256"] = self.sha256
        return payload


def parse_file_ref(value: object) -> FileRef | None:
    """Read a ``{repository, path, sha256}`` mapping; anything else is not a reference."""
    if not isinstance(value, dict):
        return None
    mapping = cast(dict[str, Any], value)
    repository = mapping.get("repository")
    path = mapping.get("path")
    if not isinstance(repository, str) or not repository.strip():
        return None
    if not isinstance(path, str) or not path.strip("/ "):
        return None
    sha256 = mapping.get("sha256")
    return FileRef(
        repository.strip(),
        path.strip().strip("/"),
        sha256.strip().lower() if isinstance(sha256, str) and sha256.strip() else None,
    )


def _checksum_warning(flow_name: str, ref: FileRef) -> str:
    return (
        f"Flow '{flow_name}': step file '{ref.label}' here has other contents than "
        "the exported one (its checksum differs); the step uses the file found here."
    )


def file_id_lists(value: Any) -> Iterator[list[Any]]:
    """Every ``file_ids`` list anywhere in ``value``, the document's own lists.

    Step configs are plugin-defined, so the whole document is walked, as the
    check that refuses deleting a file a flow uses does.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if key == FILE_IDS_KEY and isinstance(item, list):
                yield item
            else:
                yield from file_id_lists(item)
    elif isinstance(value, list):
        for item in value:
            yield from file_id_lists(item)


def _file_path(stored: StoredFile) -> str:
    folder = (stored.folder_path or "").strip("/")
    return f"{folder}/{stored.filename}" if folder else stored.filename


async def file_refs_to_payloads(db: AsyncSession, definition: dict[str, Any]) -> dict[str, Any]:
    """Export: rewrite the ids in every ``file_ids`` list to file references.

    An id with no live file in the active org is left as it is: there is no
    name to write, and an import keeps it as an id. That includes a file the
    shared organization publishes, which a step may use but this one does not
    own. Operates on
    ``definition`` in place and returns it.
    """
    lists = list(file_id_lists(definition))
    ids = {parsed for items in lists for item in items if (parsed := as_uuid(item)) is not None}
    if not ids:
        return definition
    rows = (
        await db.execute(
            select(StoredFile, FileRepository.name)
            .join(FileRepository, FileRepository.id == StoredFile.file_repository_id)
            .where(
                StoredFile.id.in_(ids),
                StoredFile.deleted_at.is_(None),
                *_own_org(StoredFile, FileRepository),
            )
        )
    ).all()
    ref_by_id = {
        stored.id: FileRef(repository_name, _file_path(stored), stored.sha256)
        for stored, repository_name in rows
    }
    for items in lists:
        for index, item in enumerate(items):
            parsed = as_uuid(item)
            if parsed in ref_by_id:
                items[index] = ref_by_id[parsed].as_payload()
    return definition


async def file_refs_to_ids(
    db: AsyncSession,
    definition: dict[str, Any],
    *,
    flow_name: str,
    planned: dict[tuple[str, str], str | None] | None = None,
) -> list[str]:
    """Import: rewrite the file references in every ``file_ids`` list to ids.

    A reference that matches no file in the active org drops out of its list
    (a step can only use a file id), and one whose file has other contents
    than the bundle's hash is kept. Both are returned as warnings, so a flow
    never loses or changes a file without a word. Ids are kept as they are.
    Operates on ``definition`` in place.

    ``planned`` maps the ``(repository, path)`` of each file a preview's
    bundle adds to its checksum: such a file is not in the database yet, so
    it counts as found, and only a checksum that differs is reported.
    """
    lists = list(file_id_lists(definition))
    refs = {ref for items in lists for item in items if (ref := parse_file_ref(item)) is not None}
    warnings: list[str] = []
    for ref in sorted(refs, key=lambda r: r.label):
        key = (ref.repository, ref.path)
        if planned and key in planned and ref.sha256 and planned[key] not in (None, ref.sha256):
            warnings.append(_checksum_warning(flow_name, ref))
    refs = {ref for ref in refs if (ref.repository, ref.path) not in (planned or {})}
    if not refs:
        return warnings
    rows = (
        await db.execute(
            select(StoredFile, FileRepository.name)
            .join(FileRepository, FileRepository.id == StoredFile.file_repository_id)
            .where(
                FileRepository.name.in_({ref.repository for ref in refs}),
                StoredFile.filename.in_({ref.path.rsplit("/", 1)[-1] for ref in refs}),
                StoredFile.deleted_at.is_(None),
                *_own_org(StoredFile, FileRepository),
            )
        )
    ).all()
    resolved: dict[FileRef, StoredFile] = {}
    for ref in sorted(refs, key=lambda r: r.label):
        matches = [
            stored
            for stored, repository_name in rows
            if repository_name == ref.repository and _file_path(stored) == ref.path
        ]
        if ref.sha256 and len(matches) > 1:
            matches = [stored for stored in matches if stored.sha256 == ref.sha256] or matches
        if len(matches) != 1:
            reason = "no such file" if not matches else "more than one file has that path"
            warnings.append(
                f"Flow '{flow_name}': step file '{ref.label}' was not found ({reason}); "
                "the step was imported without it. Upload the file or pick another one."
            )
            continue
        resolved[ref] = matches[0]
        if ref.sha256 and matches[0].sha256 != ref.sha256:
            warnings.append(_checksum_warning(flow_name, ref))
    for items in lists:
        kept: list[Any] = []
        for item in items:
            ref = parse_file_ref(item)
            if ref is None:
                kept.append(item)
            elif ref in resolved:
                kept.append(str(resolved[ref].id))
        items[:] = kept
    return warnings
