# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for flows and their attachments.

A flow is the one family that is not a single record: its graph definition, attached
files, Git settings, and notification subscriptions travel together, and the
exploded layout writes them as a directory rather than one document.
"""

from __future__ import annotations

import copy
import hashlib
import logging
from collections.abc import Iterable, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncChangeKind, PlatformSyncResourceFamily, SyncMode

from .....models import (
    FlowAttachment,
    FlowDefinition,
    GitRepository,
    NotificationDestination,
)
from .....schemas_config_exchange import FlowBundle
from .....services.egress_admission import (
    clamp_container_egress_for_import,
    refuse_host_access_additions_for_import,
    refuse_host_access_attachment_changes_for_import,
)
from .....tenancy import Unscoped
from .....utils import validate_attachment_path
from ....flow_serializer import deserialize_flow_definition, serialize_flow_definition
from ....flow_versioning import (
    commit_flow_draft_snapshot,
    flow_draft_needs_commit,
    host_access_attachment_publication_steps,
)
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_optional_str, _coerce_tags, _slug
from .portable_refs import (
    DeviceRef,
    as_uuid,
    device_ids_by_ref,
    device_refs_by_id,
    file_refs_to_ids,
    file_refs_to_payloads,
    parse_device_ref,
)

logger = logging.getLogger(__name__)


class FlowAttachmentPayload(BaseModel):
    """Payload for one file attached to a flow, carried inline with its hash and size."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = None
    flow: str
    filename: str
    content: str
    git_repository: str | None = None
    git_file_path: str | None = None
    content_hash: str | None = None
    size_bytes: int | None = None


class _AttachmentSnapshot(Protocol):
    """The attachment fields this adapter reads, whatever the concrete source type."""

    filename: str
    content: str | None


@dataclass(slots=True)
class FlowExplodedPayload:
    """A flow decomposed into the parts the exploded layout writes as separate files."""

    flow_definition: dict[str, Any]
    attachments: dict[str, bytes]
    git_settings: dict[str, Any] | None
    notification_subscriptions: list[dict[str, Any]] | None


@dataclass(slots=True)
class FlowAttachmentSnapshot:
    """One attachment's filename and contents, as read for export."""

    filename: str
    content: str | None


def _coerce_manual_runs_enabled(payload: dict[str, Any]) -> bool:
    """Read a flow's manual-run switch out of an exchange payload.

    Only ``False`` turns it off. Anything else -- absent, null, or a value some
    hand-edited file put there -- means manual runs are allowed, which is both
    the default and what every bundle written before this field said.
    """
    return payload.get("manual_runs_enabled") is not False


def _canonical_model_dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=True)


def _device_fields(definition: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(field id, data)`` for every device-target field of the interface graph.

    A device-target field (``field_type == "inventory.device"``) stores its
    preselected default targets in ``default_value`` as a list. In the database
    those are device UUIDs; on the wire they must be portable device names so a
    flow's default targets survive export/import onto another instance. The
    ``data`` dicts are the graph's own, so callers can translate them in place.
    A field without a ``field_id`` is keyed by its node id.
    """
    graph = definition.get("form")
    if not isinstance(graph, dict):
        return []
    found: list[tuple[str, dict[str, Any]]] = []
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        if data.get("field_type") != "inventory.device":
            continue
        found.append((str(data.get("field_id") or node.get("id") or ""), data))
    return found


def _device_default_fields(definition: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return the device-target fields whose ``default_value`` is a non-empty list."""
    return [
        (field_id, data)
        for field_id, data in _device_fields(definition)
        if isinstance(data.get("default_value"), list) and data["default_value"]
    ]


@dataclass(frozen=True, slots=True)
class UnresolvedDefaultTargets:
    """A device-target field whose imported default named devices that do not exist.

    ``requested`` is every device the bundle gave the field, in order (a
    :class:`DeviceRef`, or for older callers a bare name), ``missing`` the
    labels of those no single device matched, and ``stored`` the device ids
    the field was written with — enough for a later pass to resolve the field
    again once the devices exist (see :func:`resolve_late_default_targets`).
    """

    field_id: str
    requested: tuple[DeviceRef | str, ...]
    missing: tuple[str, ...]
    stored: tuple[str, ...]

    def describe(self, flow_name: str) -> str:
        """Return the import warning for this field of ``flow_name``."""
        return (
            f"Flow '{flow_name}': default targets of field '{self.field_id}' name devices "
            f"that do not exist, or that match more than one device: "
            f"{', '.join(self.missing)}; the field was imported without them."
        )


# Unresolved default-target fields per imported flow, keyed by the org scope the
# flow was imported under and its name. A later import of the same flow replaces
# its entry, so the map always describes the flow as it now stands.
PendingDefaultTargets = dict[tuple[UUID | Unscoped, str], list[UnresolvedDefaultTargets]]


async def _default_targets_ids_to_names(
    db: AsyncSession, definition: dict[str, Any], *, keep_unknown: bool = False
) -> dict[str, Any]:
    """Export: rewrite device-target ``default_value`` UUIDs to device references.

    Each becomes ``{inventory, name, provider}`` (see :mod:`.portable_refs`):
    a device name is unique only within its inventory. Stale ids (devices
    that no longer exist, or belong to another org and so fall outside the
    org-scoped query) drop out of an export, mirroring how other portable
    references behave. ``keep_unknown`` keeps them as ids instead, for text
    an editor saves back: dropping one there would read as an edit nobody
    made. Operates on ``definition`` in place and returns it.
    """
    fields = _device_default_fields(definition)
    if not fields:
        return definition
    ref_by_id = await device_refs_by_id(
        db, (value for _field_id, data in fields for value in data["default_value"])
    )
    for _field_id, data in fields:
        values: list[Any] = []
        for value in data["default_value"]:
            ref = ref_by_id.get(str(value))
            if ref is not None:
                values.append(ref.as_payload())
            elif keep_unknown:
                values.append(value)
        data["default_value"] = values
    return definition


def _resolve_default_values(
    values: Sequence[Any], id_by_ref: dict[DeviceRef, str]
) -> tuple[list[str], list[str]]:
    """The ids ``values`` resolve to, in order, and the labels of those that do not.

    A value that is already a device id is kept where it stands (a bundle or
    an edited text may hold one); every other value is a device reference.
    """
    stored: list[str] = []
    missing: list[str] = []
    for value in values:
        if as_uuid(value) is not None and not isinstance(value, DeviceRef):
            stored.append(str(value))
        elif (ref := parse_device_ref(value)) is not None:
            if ref in id_by_ref:
                stored.append(id_by_ref[ref])
            else:
                missing.append(ref.label)
    return stored, list(dict.fromkeys(missing))


def _references(values: Iterable[Any]) -> set[DeviceRef]:
    """The device references among ``values``, leaving out device ids."""
    found: set[DeviceRef] = set()
    for value in values:
        if as_uuid(value) is not None and not isinstance(value, DeviceRef):
            continue
        ref = parse_device_ref(value)
        if ref is not None:
            found.add(ref)
    return found


async def _default_targets_names_to_ids(
    db: AsyncSession,
    definition: dict[str, Any],
    *,
    planned_local: set[str] | None = None,
) -> tuple[dict[str, Any], list[UnresolvedDefaultTargets]]:
    """Import: rewrite device-target ``default_value`` references to device UUIDs.

    Each entry is a ``{inventory, name, provider}`` reference, a bare name
    from a bundle written before references carried the inventory, or a
    device id, which is kept as it is. References resolve against the active
    org's devices (the import binds the tenancy net to the bundle's org). One
    with no matching device, or with more than one, drops out — e.g. a
    provider-synced device that has not been synced yet — because run
    creation only accepts device ids in a default. It is not dropped
    silently: each field that lost one is returned so the caller can warn
    about it and, once inventory has caught up, resolve it again.
    ``planned_local`` is for a preview (see :func:`device_ids_by_ref`).
    Operates on ``definition`` in place.
    """
    fields = _device_default_fields(definition)
    if not fields:
        return definition, []
    id_by_ref = await device_ids_by_ref(
        db,
        _references(value for _field_id, data in fields for value in data["default_value"]),
        planned_local=planned_local,
    )
    unresolved: list[UnresolvedDefaultTargets] = []
    for field_id, data in fields:
        requested = tuple(
            parse_device_ref(value) if as_uuid(value) is None else str(value)
            for value in data["default_value"]
        )
        stored, missing = _resolve_default_values(data["default_value"], id_by_ref)
        data["default_value"] = stored
        if missing:
            unresolved.append(
                UnresolvedDefaultTargets(
                    field_id=field_id,
                    requested=tuple(item for item in requested if item is not None),
                    missing=tuple(missing),
                    stored=tuple(stored),
                )
            )
    return definition, unresolved


_NOTIFY_HANDLER = "flow.notify"


def _notify_destination_settings(definition: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the settings maps of ``flow.notify`` steps that name a destination.

    A step reads ``config`` and ``params``, so either may hold
    ``destination_id``. The maps are the graph's own, so callers can translate
    them in place.
    """
    graph = definition.get("graph")
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    found: list[dict[str, Any]] = []
    for node in nodes or []:
        if not isinstance(node, dict) or node.get("handler") != _NOTIFY_HANDLER:
            continue
        for key in ("config", "params"):
            settings = node.get(key)
            if not isinstance(settings, dict):
                continue
            value = settings.get("destination_id")
            if isinstance(value, str) and value.strip():
                found.append(settings)
    return found


def _as_uuid(value: str) -> UUID | None:
    try:
        return UUID(value.strip())
    except ValueError:
        return None


async def _notify_destinations_ids_to_names(
    db: AsyncSession, definition: dict[str, Any]
) -> dict[str, Any]:
    """Export: rewrite the ``destination_id`` of ``flow.notify`` steps to the name.

    In the database the field holds the destination's UUID, which means
    nothing on another instance or in another organization; on the wire it is
    the portable destination name, as for flow subscriptions. An id with no
    live destination in the active org is left as it is: there is no name to
    write. Operates on ``definition`` in place and returns it.
    """
    settings_maps = _notify_destination_settings(definition)
    ids = {parsed for s in settings_maps if (parsed := _as_uuid(s["destination_id"])) is not None}
    if not ids:
        return definition
    rows = (
        await db.execute(
            select(NotificationDestination.id, NotificationDestination.name).where(
                NotificationDestination.id.in_(ids),
                NotificationDestination.deleted_at.is_(None),
            )
        )
    ).all()
    name_by_id = {row.id: row.name for row in rows}
    for settings in settings_maps:
        parsed = _as_uuid(settings["destination_id"])
        if parsed in name_by_id:
            settings["destination_id"] = name_by_id[parsed]
    return definition


async def _notify_destinations_names_to_ids(
    db: AsyncSession, definition: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Import: rewrite the ``destination_id`` of ``flow.notify`` steps to the UUID.

    Names are resolved against the active org's destinations, which a bundle
    applies before its flows. A value that is already a UUID is kept, so
    bundles written before names were exported import as they did. A name with
    no destination is kept too, and returned, so the step shows what it was
    meant to notify instead of losing it. Operates on ``definition`` in place.
    """
    settings_maps = _notify_destination_settings(definition)
    names = {
        s["destination_id"].strip() for s in settings_maps if _as_uuid(s["destination_id"]) is None
    }
    if not names:
        return definition, []
    rows = (
        await db.execute(
            select(NotificationDestination.name, NotificationDestination.id).where(
                NotificationDestination.name.in_(names),
                NotificationDestination.deleted_at.is_(None),
            )
        )
    ).all()
    id_by_name = {row.name: str(row.id) for row in rows}
    for settings in settings_maps:
        name = settings["destination_id"].strip()
        if name in id_by_name:
            settings["destination_id"] = id_by_name[name]
    return definition, sorted(names - set(id_by_name))


def _build_embedded_notification(payload: dict[str, Any]) -> dict[str, Any] | None:
    destination = payload.get("destination")
    event = payload.get("event")
    if not destination or not event:
        return None

    embedded: dict[str, Any] = {
        "destination": destination,
        "event": event,
    }

    enabled = payload.get("enabled")
    if enabled is False:
        embedded["enabled"] = False

    filters_json = payload.get("filters_json")
    if isinstance(filters_json, dict) and filters_json:
        embedded["filters_json"] = filters_json

    return embedded


async def build_flow_exploded_payload(
    db: AsyncSession,
    *,
    flow_name: str,
    flow_description: str | None,
    flow_tags: dict[str, Any] | None = None,
    flow_pinned: bool | None = None,
    flow_manual_runs_enabled: bool | None = None,
    definition: dict[str, Any],
    attachments: Sequence[_AttachmentSnapshot],
    git_settings: dict[str, Any] | None,
) -> FlowExplodedPayload:
    """Normalize a single-flow exploded payload via adapters.

    This helper centralizes flow/attachment/notification payload shaping used by
    flow-scoped git export and push paths.
    """

    flow_adapter = FlowAdapter()
    flow_payload = flow_adapter.validate(
        {
            "kind": "definition",
            "name": flow_name,
            "description": flow_description,
            "tags": dict(flow_tags) if flow_tags else None,
            "pinned": True if flow_pinned else None,
            # Only the refusal is written: manual runs are the default, so a flow
            # nobody restricted exports exactly as it did before this switch.
            "manual_runs_enabled": False if flow_manual_runs_enabled is False else None,
            "definition": definition,
            "git_repository": (git_settings or {}).get("repository"),
            "git_path": (git_settings or {}).get("path"),
            "git_branch": (git_settings or {}).get("branch"),
            "sync_mode": (git_settings or {}).get("sync_mode"),
            "auto_commit": (git_settings or {}).get("auto_commit"),
        }
    )
    normalized_flow = _canonical_model_dump(flow_payload)

    normalized_definition = normalized_flow.get("definition")
    definition_payload = (
        normalized_definition if isinstance(normalized_definition, dict) else definition
    )

    serialized_definition = await _default_targets_ids_to_names(
        db,
        serialize_flow_definition(
            definition_payload,
            flow_name=flow_name,
            flow_description=flow_description,
        ),
    )
    serialized_definition = await _notify_destinations_ids_to_names(db, serialized_definition)
    serialized_definition = await file_refs_to_payloads(db, serialized_definition)

    normalized_git_settings: dict[str, Any] | None = None
    if git_settings is not None:
        normalized_git_settings = {
            key: value
            for key, value in {
                "repository": normalized_flow.get("git_repository"),
                "path": normalized_flow.get("git_path"),
                "branch": normalized_flow.get("git_branch"),
                "sync_mode": normalized_flow.get("sync_mode"),
                "auto_commit": normalized_flow.get("auto_commit"),
            }.items()
            if value is not None
        }

    attachment_bytes: dict[str, bytes] = {}
    for attachment in attachments:
        attachment_payload = flow_adapter.validate(
            {
                "kind": "attachment",
                "flow": flow_name,
                "filename": attachment.filename,
                "content": attachment.content or "",
            }
        )
        normalized_attachment = _canonical_model_dump(attachment_payload)
        filename = str(normalized_attachment.get("filename") or attachment.filename)
        content = str(normalized_attachment.get("content") or "")
        attachment_bytes[filename] = content.encode("utf-8")

    from .flow_notification_subscription import FlowNotificationSubscriptionAdapter

    notification_adapter = FlowNotificationSubscriptionAdapter()
    notification_items = await notification_adapter.export_items(db)
    notifications: list[dict[str, Any]] = []
    for item in notification_items:
        payload = item.payload
        if payload.get("flow") != flow_name:
            continue
        embedded = _build_embedded_notification(payload)
        if embedded is not None:
            notifications.append(embedded)

    notifications = sorted(
        notifications,
        key=lambda sub: (str(sub["destination"]), str(sub["event"])),
    )

    return FlowExplodedPayload(
        flow_definition=serialized_definition,
        attachments=attachment_bytes,
        git_settings=normalized_git_settings,
        notification_subscriptions=notifications or None,
    )


class FlowAdapter(PlatformSyncAdapter):
    """Exports and applies flows.

    Payloads are polymorphic: an entry is either a flow or one of its attachments,
    distinguished by an explicit ``kind`` or by carrying ``flow``, ``filename`` and
    ``content`` together.
    """

    family = PlatformSyncResourceFamily.FLOW
    _ATTACHMENT_KEY_MARKER = "/attachments/"

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`FlowBundle`; attachments are routed separately by :meth:`validate`."""
        return FlowBundle

    def validate(self, payload: dict[str, Any]) -> BaseModel:
        """Validate ``payload`` as either a flow definition or an attachment.

        Unlike the base implementation, this picks the model per entry: an
        attachment (explicit ``kind: attachment``, or ``flow``, ``filename``
        and ``content`` carried together) parses as
        :class:`FlowAttachmentPayload`; anything else has ``kind`` stripped and
        parses as :class:`FlowBundle`.
        """
        kind = payload.get("kind") if isinstance(payload.get("kind"), str) else None
        if kind == "attachment" or (
            "content" in payload and "filename" in payload and "flow" in payload
        ):
            return FlowAttachmentPayload.model_validate(payload)
        cleaned = dict(payload)
        cleaned.pop("kind", None)
        return FlowBundle.model_validate(cleaned)

    def diff(self, desired: BaseModel, live: dict[str, Any] | None) -> PlatformSyncChangeKind:
        """Classify ``desired`` against ``live`` once both are in the same shape.

        The base rule compares a model dump with the live dict as it is. A
        flow's live payload is the raw export — it carries ``kind: definition``
        and only the keys the exporter writes — while :meth:`validate` strips
        ``kind`` and a model dump materializes every optional field, so taken
        as they are the two never matched and a definition pull could never be
        a no-op. Both sides go through :meth:`validate` and the same canonical
        dump here; a live payload the model refuses equals nothing.
        """
        if live is None:
            return PlatformSyncChangeKind.CREATE
        try:
            live_model = self.validate(live)
        except ValidationError:
            return PlatformSyncChangeKind.UPDATE
        if _canonical_model_dump(desired) == _canonical_model_dump(live_model):
            return PlatformSyncChangeKind.NOOP
        return PlatformSyncChangeKind.UPDATE

    @classmethod
    def _attachment_natural_key(cls, flow_name: str, filename: str) -> str:
        return f"{flow_name}{cls._ATTACHMENT_KEY_MARKER}{filename}"

    @classmethod
    def _parse_attachment_natural_key(cls, natural_key: str) -> tuple[str, str] | None:
        if cls._ATTACHMENT_KEY_MARKER not in natural_key:
            return None
        flow_name, filename = natural_key.split(cls._ATTACHMENT_KEY_MARKER, 1)
        flow_name = flow_name.strip()
        filename = filename.strip()
        if not flow_name or not filename:
            return None
        return flow_name, filename

    @staticmethod
    def _attachment_relative_path(flow_name: str, filename: str) -> str:
        filename_digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8]
        filename_slug = _slug(filename.replace("/", "-"))
        return f"flows/attachments/{_slug(flow_name)}/{filename_slug}-{filename_digest}.yaml"

    @staticmethod
    async def _latest_flow_by_name(db: AsyncSession, flow_name: str) -> FlowDefinition | None:
        return (
            await db.execute(
                select(FlowDefinition)
                .where(
                    FlowDefinition.name == flow_name,
                    FlowDefinition.deleted_at.is_(None),
                )
                .order_by(FlowDefinition.version.desc(), FlowDefinition.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    @staticmethod
    async def _resolve_git_repository_id(
        db: AsyncSession,
        payload: dict[str, object],
        *,
        flow_name: str,
    ) -> UUID | None:
        git_repository = payload.get("git_repository")
        if isinstance(git_repository, str) and git_repository.strip():
            repo = (
                await db.execute(
                    select(GitRepository).where(
                        GitRepository.name == git_repository.strip(),
                        GitRepository.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if repo is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=(
                        "Flow references missing git repository "
                        f"'{git_repository.strip()}' (flow='{flow_name}')"
                    ),
                )
            return repo.id

        git_repository_id = payload.get("git_repository_id")
        if not isinstance(git_repository_id, str) or not git_repository_id.strip():
            return None

        try:
            parsed_id = UUID(git_repository_id.strip())
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    "Flow references malformed git repository id "
                    f"'{git_repository_id.strip()}' (flow='{flow_name}')"
                ),
            ) from exc

        repo = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.id == parsed_id,
                    GitRepository.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if repo is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    "Flow references missing git repository id "
                    f"'{git_repository_id.strip()}' (flow='{flow_name}')"
                ),
            )
        return repo.id

    @staticmethod
    def _coerce_sync_mode(value: object) -> SyncMode | None:
        if isinstance(value, SyncMode):
            return value
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            return SyncMode(value.strip())
        except ValueError:
            return None

    @staticmethod
    def _coerce_optional_datetime(value: object) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not value.strip():
            return None
        normalized = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(normalized)
        except ValueError:
            return None

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export the latest live version of each flow, followed by its attachments.

        Only the highest version per flow name is exported. Definitions are
        serialized with device-target default UUIDs rewritten to portable
        device names, and git repository ids are translated to repository
        names.
        """
        return await self._export_rows(db, select(FlowDefinition))

    async def export_named_items(
        self, db: AsyncSession, names: Set[str]
    ) -> list[AdapterExportItem]:
        """Export the flows called ``names``, with their attachments."""
        return await self._export_rows(
            db, select(FlowDefinition).where(FlowDefinition.name.in_(names))
        )

    async def _export_rows(
        self, db: AsyncSession, query: Select[tuple[FlowDefinition]]
    ) -> list[AdapterExportItem]:
        all_rows = (
            (
                await db.execute(
                    query.where(FlowDefinition.deleted_at.is_(None)).order_by(
                        FlowDefinition.name.asc(),
                        FlowDefinition.version.desc(),
                        FlowDefinition.created_at.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )

        rows: list[FlowDefinition] = []
        seen_names: set[str] = set()
        for row in all_rows:
            if row.name in seen_names:
                continue
            seen_names.add(row.name)
            rows.append(row)

        flow_ids = [row.id for row in rows]
        attachments = (
            (
                await db.execute(
                    select(FlowAttachment, FlowDefinition.name)
                    .join(FlowDefinition, FlowAttachment.flow_id == FlowDefinition.id)
                    .where(
                        FlowDefinition.deleted_at.is_(None),
                        FlowAttachment.flow_id.in_(flow_ids),
                    )
                    .order_by(FlowDefinition.name.asc(), FlowAttachment.filename.asc())
                )
            ).all()
            if flow_ids
            else []
        )

        all_git_repo_ids = sorted(
            {row.git_repo_id for row in rows if row.git_repo_id is not None}
            | {a.git_repo_id for a, _ in attachments if a.git_repo_id is not None}
        )
        repo_name_by_id: dict[object, str] = {}
        if all_git_repo_ids:
            repos = (
                (
                    await db.execute(
                        select(GitRepository).where(
                            GitRepository.id.in_(all_git_repo_ids),
                            GitRepository.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            repo_name_by_id = {repo.id: repo.name for repo in repos}

        # Serialize each definition and translate device-target default_value
        # UUIDs to portable device names before building the export payloads.
        definition_by_row_id: dict[object, dict[str, Any]] = {}
        for row in rows:
            serialized = serialize_flow_definition(
                row.definition_json or {},
                flow_name=row.name,
                flow_description=row.description,
            )
            serialized = await _default_targets_ids_to_names(db, serialized)
            serialized = await _notify_destinations_ids_to_names(db, serialized)
            definition_by_row_id[row.id] = await file_refs_to_payloads(db, serialized)

        exports = [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"flows/{_slug(row.name)}.yaml",
                payload={
                    "kind": "definition",
                    "name": row.name,
                    "description": row.description,
                    # Emitted only when set, so an untagged flow's exported
                    # file stays byte-identical to what it was before tags.
                    "tags": dict(row.tags) if row.tags else None,
                    # Same rule: only when set, so an unpinned flow's file is
                    # the one it was before flows could be pinned.
                    "pinned": True if row.pinned else None,
                    # Same rule again, inverted because manual runs are the
                    # default: only the refusal is worth writing down.
                    "manual_runs_enabled": False if not row.manual_runs_enabled else None,
                    "definition": definition_by_row_id[row.id],
                    "git_repository": repo_name_by_id.get(row.git_repo_id),
                    "git_path": row.git_path,
                    "git_branch": row.git_branch,
                    "sync_mode": row.sync_mode.value
                    if isinstance(row.sync_mode, SyncMode)
                    else None,
                    "auto_commit": (
                        row.auto_commit if row.git_repo_id in repo_name_by_id else None
                    ),
                },
            )
            for row in rows
        ]

        for attachment, flow_name in attachments:
            exports.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=self._attachment_natural_key(flow_name, attachment.filename),
                    relative_path=self._attachment_relative_path(flow_name, attachment.filename),
                    payload={
                        "kind": "attachment",
                        "flow": flow_name,
                        "filename": attachment.filename,
                        "content": attachment.content,
                        "content_hash": attachment.content_hash,
                        "size_bytes": attachment.size_bytes,
                        "git_repository": repo_name_by_id.get(attachment.git_repo_id),
                        "git_file_path": attachment.git_file_path,
                    },
                )
            )

        return exports

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the live flow and attachment payloads keyed by natural key."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self,
        db: AsyncSession,
        natural_key: str,
        payload: dict[str, object],
        *,
        unresolved_default_targets: list[UnresolvedDefaultTargets] | None = None,
        reference_warnings: list[str] | None = None,
        allow_host_access: bool = False,
    ) -> None:
        """Create or update a flow definition, or one of its attachments.

        An attachment payload attaches to the latest live flow of that name
        (missing flow: ``OPERATOR_ACTION_REQUIRED``), with content hash and
        size recomputed from the imported content. A definition payload is
        hydrated, its portable device-target default names are resolved back to
        this org's device ids, and egress-widening step params are clamped
        before the row is written; an update bumps the flow version unless
        ``increment_version`` is ``False``. Default-target names that match no
        device are appended to ``unresolved_default_targets`` when given, and
        logged either way. Step file references are resolved to this org's
        file ids the same way; one that matches no file, or a file with other
        contents, is a warning appended to ``reference_warnings`` when given.

        ``allow_host_access``: an admin requested the import, so it may add or
        change container host-access options. Otherwise it may only keep the
        ones the flow's steps already hold, and
        :class:`~apps.api.services.egress_admission.HostAccessImportError` is
        raised for anything else, as for a non-admin Git pull.
        """
        kind = payload.get("kind") if isinstance(payload.get("kind"), str) else None
        parsed_attachment_key = self._parse_attachment_natural_key(natural_key)
        is_attachment_payload = kind == "attachment" or (
            parsed_attachment_key is not None and kind != "definition"
        )

        if is_attachment_payload:
            flow_name_value = (
                payload.get("flow") if isinstance(payload.get("flow"), str) else None
            ) or (parsed_attachment_key[0] if parsed_attachment_key else None)
            if not isinstance(flow_name_value, str) or not flow_name_value.strip():
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=(
                        "Flow attachment payload is missing 'flow' or an attachment natural key"
                    ),
                )
            flow_name = flow_name_value.strip()

            flow = await self._latest_flow_by_name(db, flow_name)
            if flow is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=f"Flow attachment dependency is missing flow '{flow_name}'",
                )

            filename_value = payload.get("filename")
            filename = filename_value if isinstance(filename_value, str) else None
            if filename is None and parsed_attachment_key is not None:
                filename = parsed_attachment_key[1]
            if not filename:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail="Flow attachment payload is missing 'filename'",
                )
            filename = filename.strip()

            path_error = validate_attachment_path(filename)
            if path_error:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"Invalid flow attachment filename '{filename}': {path_error}",
                )

            content = payload.get("content")
            if not isinstance(content, str):
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"Flow attachment '{natural_key}' is missing string content",
                )

            content_bytes = content.encode("utf-8")
            content_hash = hashlib.sha256(content_bytes).hexdigest()
            size_bytes = len(content_bytes)

            if not isinstance(flow_name, str):
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail="Flow attachment payload resolved to a non-string flow name",
                )
            attachment_git_repo_id = await self._resolve_git_repository_id(
                db, payload, flow_name=flow_name
            )
            attachment_git_file_path = _coerce_optional_str(payload.get("git_file_path"))
            attachment_last_synced_sha = _coerce_optional_str(payload.get("last_synced_sha"))
            attachment_last_synced_at = self._coerce_optional_datetime(
                payload.get("last_synced_at")
            )

            existing_attachment = (
                await db.execute(
                    select(FlowAttachment).where(
                        FlowAttachment.flow_id == flow.id,
                        FlowAttachment.filename == filename,
                    )
                )
            ).scalar_one_or_none()
            # Attachments a host-access step mounts are part of what it runs:
            # only an admin's import may change them, as with the step itself.
            if not allow_host_access and (
                existing_attachment is None or existing_attachment.content_hash != content_hash
            ):
                refuse_host_access_attachment_changes_for_import(
                    flow.definition_json if isinstance(flow.definition_json, dict) else None,
                    [filename],
                )

            if existing_attachment is None:
                db.add(
                    FlowAttachment(
                        id=uuid4(),
                        flow_id=flow.id,
                        filename=filename,
                        content=content,
                        content_hash=content_hash,
                        size_bytes=size_bytes,
                        git_repo_id=attachment_git_repo_id,
                        git_file_path=attachment_git_file_path,
                        last_synced_sha=attachment_last_synced_sha,
                        last_synced_at=attachment_last_synced_at,
                    )
                )
                return

            existing_attachment.content = content
            existing_attachment.content_hash = content_hash
            existing_attachment.size_bytes = size_bytes
            existing_attachment.git_repo_id = attachment_git_repo_id
            existing_attachment.git_file_path = attachment_git_file_path
            existing_attachment.last_synced_sha = attachment_last_synced_sha
            existing_attachment.last_synced_at = attachment_last_synced_at
            return

        name = str(payload.get("name") or natural_key)
        definition = payload.get("definition")
        hydrated = deserialize_flow_definition(definition if isinstance(definition, dict) else {})
        # Resolve portable device-target default names back to this org's
        # device UUIDs (bind happens on the caller's org context). A name with
        # no device yet is left out of the default; callers that can report it
        # pass a list to collect it, and this log line is the backstop for the
        # ones that cannot, as with the egress clamp below.
        hydrated, unresolved = await _default_targets_names_to_ids(db, hydrated)
        for gap in unresolved:
            logger.warning("%s", gap.describe(name))
        if unresolved_default_targets is not None:
            unresolved_default_targets.extend(unresolved)
        # The same for the destination a flow.notify step names. A bundle applies
        # its destinations before its flows, so a name is missing only when the
        # bundle does not carry the destination and the org does not have it.
        hydrated, missing_destinations = await _notify_destinations_names_to_ids(db, hydrated)
        for warning in await file_refs_to_ids(db, hydrated, flow_name=name):
            logger.warning("%s", warning)
            if reference_warnings is not None:
                reference_warnings.append(warning)
        if missing_destinations:
            logger.warning(
                "Flow %r: flow.notify steps name destinations that do not exist: %s",
                name,
                ", ".join(missing_destinations),
            )
        # Egress admission for a write that carries no principal: whatever is
        # in the repository is admitted as non-admin-authored, so step params
        # that widen the flow policy are clamped here — the same choke point
        # for platform sync and git pull, neither of which can bypass it.
        # Import-time callers report these through their own channels (plan
        # warnings, pull history); this log line is the backstop for any
        # caller that does not.
        hydrated, egress_reports = clamp_container_egress_for_import(hydrated)
        for report in egress_reports:
            logger.warning("Egress clamp on imported flow %r: %s", name, report)
        git_repo_id = await self._resolve_git_repository_id(db, payload, flow_name=name)
        git_path = _coerce_optional_str(payload.get("git_path"))
        git_branch = _coerce_optional_str(payload.get("git_branch"))
        sync_mode = self._coerce_sync_mode(payload.get("sync_mode"))

        existing = await self._latest_flow_by_name(db, name)

        # Host-access options (privileged, the docker socket, host network or
        # pid, extra mounts) are admin-only when a flow is saved. An import
        # with no admin behind it — a scheduled platform sync apply, or a
        # non-admin's sync or Configuration Exchange import — may bring back
        # what an admin already stored on a step, but adding or changing an
        # option fails, exactly as for a Git pull. The clamp above cannot do
        # this: under an open flow policy it admits these options unchanged.
        if not allow_host_access:
            baseline = existing.definition_json if existing is not None else None
            refuse_host_access_additions_for_import(
                hydrated, baseline if isinstance(baseline, dict) else None
            )

        if existing is None:
            auto_commit_value = payload.get("auto_commit")
            db.add(
                FlowDefinition(
                    id=uuid4(),
                    name=name,
                    description=_coerce_optional_str(payload.get("description")),
                    tags=_coerce_tags(payload.get("tags")),
                    pinned=bool(payload.get("pinned")),
                    manual_runs_enabled=_coerce_manual_runs_enabled(payload),
                    definition_json=hydrated,
                    version=1,
                    git_repo_id=git_repo_id,
                    git_path=git_path,
                    git_branch=git_branch,
                    sync_mode=sync_mode,
                    auto_commit=bool(auto_commit_value)
                    if isinstance(auto_commit_value, bool)
                    else True,
                )
            )
            return

        existing.description = _coerce_optional_str(payload.get("description"))
        existing.tags = _coerce_tags(payload.get("tags"))
        # Absent means "not pinned": a bundle carries the whole flow, so an
        # omitted pin is a removed one, exactly as an omitted tag key is.
        existing.pinned = bool(payload.get("pinned"))
        # Absent means "manual runs allowed", for the same reason: a bundle
        # carries the whole flow, so an omitted refusal is a lifted one.
        existing.manual_runs_enabled = _coerce_manual_runs_enabled(payload)
        existing.definition_json = hydrated
        increment_version = payload.get("increment_version")
        if increment_version is not False:
            existing.version = (existing.version or 0) + 1
        existing.git_repo_id = git_repo_id
        existing.git_path = git_path
        existing.git_branch = git_branch
        existing.sync_mode = sync_mode
        if isinstance(payload.get("auto_commit"), bool):
            existing.auto_commit = bool(payload.get("auto_commit"))
        existing.updated_at = datetime.now(UTC)

    async def apply_delete(self, db: AsyncSession, natural_key: str) -> None:
        """Delete an attachment row, or soft-delete the flow named ``natural_key``.

        An attachment natural key hard-deletes that attachment; a flow name
        soft-deletes the latest version by stamping ``deleted_at``. Missing
        rows are a no-op.
        """
        parsed_attachment_key = self._parse_attachment_natural_key(natural_key)
        if parsed_attachment_key is not None:
            flow_name, filename = parsed_attachment_key
            flow = await self._latest_flow_by_name(db, flow_name)
            if flow is None:
                return

            attachment = (
                await db.execute(
                    select(FlowAttachment).where(
                        FlowAttachment.flow_id == flow.id,
                        FlowAttachment.filename == filename,
                    )
                )
            ).scalar_one_or_none()
            if attachment is None:
                return
            await db.delete(attachment)
            return

        existing = await self._latest_flow_by_name(db, natural_key)
        if existing is None:
            return
        existing.deleted_at = datetime.now(UTC)
        existing.updated_at = datetime.now(UTC)


async def unresolved_flow_references(
    db: AsyncSession,
    flow_name: str,
    definition: dict[str, Any],
    *,
    planned_devices: set[str] | None = None,
    planned_files: dict[tuple[str, str], str | None] | None = None,
) -> list[str]:
    """What an import of this exported ``definition`` would warn about, for a preview.

    Resolves the device and file references of a copy, so a preview, which
    applies nothing, reports the same missing devices and files the import
    would. The database is only read. ``planned_devices`` (names of local
    devices) and ``planned_files`` (``(repository, path)`` to checksum) are
    what the same bundle adds before its flows: they count as present, as
    they will be when the import gets to the flow.
    """
    hydrated = deserialize_flow_definition(copy.deepcopy(definition))
    _hydrated, unresolved = await _default_targets_names_to_ids(
        db, hydrated, planned_local=planned_devices
    )
    warnings = [gap.describe(flow_name) for gap in unresolved]
    warnings.extend(
        await file_refs_to_ids(db, hydrated, flow_name=flow_name, planned=planned_files)
    )
    return warnings


async def resolve_references_for_save(
    db: AsyncSession, flow_name: str, definition: dict[str, Any]
) -> list[str]:
    """Turn the portable references of an edited definition back into ids.

    For a definition read from text (the flow editor's YAML tab), which shows
    devices and files the way an export does. Operates on ``definition`` in
    place and returns a warning for each reference it could not resolve.
    """
    _definition, unresolved = await _default_targets_names_to_ids(db, definition)
    warnings = [gap.describe(flow_name) for gap in unresolved]
    warnings.extend(await file_refs_to_ids(db, definition, flow_name=flow_name))
    return warnings


async def export_references(db: AsyncSession, definition: dict[str, Any]) -> dict[str, Any]:
    """Turn the device and file ids of a serialized definition into portable references.

    What every export does (see :func:`build_flow_exploded_payload`), for a
    caller that shows a flow as text. Operates on ``definition`` in place.
    """
    definition = await _default_targets_ids_to_names(db, definition, keep_unknown=True)
    return await file_refs_to_payloads(db, definition)


async def resolve_late_default_targets(
    db: AsyncSession,
    flow_name: str,
    unresolved: Sequence[UnresolvedDefaultTargets],
    *,
    created_by: str | None = None,
) -> list[UnresolvedDefaultTargets]:
    """Resolve an imported flow's default targets again, now that inventory may hold them.

    ``unresolved`` is what the import reported for the latest live flow named
    ``flow_name``, in the active org. Each field is rebuilt from the names the
    bundle gave it, in the bundle's order — but only while it still holds
    exactly the ids the import stored, so a flow edited or imported again in
    the meantime is left alone. A field that gains a device is committed as a
    new flow version, the same way an import commits its drafts, so runs see
    the new default.

    Returns each field checked, with ``missing`` narrowed to the names that
    still match no device; a field left alone is not returned.
    """
    flow = await FlowAdapter._latest_flow_by_name(db, flow_name)
    if flow is None:
        return []
    definition = copy.deepcopy(flow.definition_json or {})
    fields = _device_fields(definition)
    id_by_ref = await device_ids_by_ref(
        db, _references(value for gap in unresolved for value in gap.requested)
    )
    checked: list[UnresolvedDefaultTargets] = []
    changed = False
    for gap in unresolved:
        data = next(
            (
                data
                for field_id, data in fields
                if field_id == gap.field_id and data.get("default_value") == list(gap.stored)
            ),
            None,
        )
        if data is None:
            logger.info(
                "Default targets of field %r in flow %r changed since import; left as they are",
                gap.field_id,
                flow_name,
            )
            continue
        ids, missing = _resolve_default_values(gap.requested, id_by_ref)
        if ids != data["default_value"]:
            data["default_value"] = ids
            changed = True
        checked.append(
            UnresolvedDefaultTargets(
                field_id=gap.field_id,
                requested=gap.requested,
                missing=tuple(missing),
                stored=tuple(ids),
            )
        )
    if changed:
        flow.definition_json = definition
        flow.updated_at = datetime.now(UTC)
        # No admin is behind this commit: a draft that changes attachments a
        # host-access step mounts stays uncommitted for an admin to commit.
        if await flow_draft_needs_commit(
            db, flow
        ) and not await host_access_attachment_publication_steps(db, flow):
            await commit_flow_draft_snapshot(
                db,
                flow,
                message="Resolved default targets after inventory sync",
                created_by=created_by,
            )
    return checked
