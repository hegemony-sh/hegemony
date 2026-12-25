# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Copy flows, with the objects they use, from one organization to another.

A transfer is an export of the source organization cut down to the picked
flows and what they need, stamped with the target organization. The result is
an ordinary single-YAML bundle: the caller previews and applies it through
``POST /config-exchange/operations``, so every import rule, the plan store,
the audit entries and the operations history apply unchanged. Nothing is
written here, and nothing is ever removed from the source.

What travels with a picked flow:

* always: its attachments, the flows its ``flow.run`` steps start (and
  theirs), the destinations its ``flow.notify`` steps name, the variables any
  of them names as ``vars.NAME``, and the devices it preselects that the
  target lacks, with their sites;
* with ``include_attached``: its schedules, webhook endpoints and
  notification subscriptions, plus the destinations those notify and the
  devices the schedules target that the target lacks;
* with ``include_targets``: those devices also when the target has them
  already, so the source's version replaces the target's.

What does not: secret values (references are kept, and ``orgs/<source>/``
paths are pointed at ``orgs/<target>/``), Git links (two flows must not write
one file), and ids, which mean nothing in another organization.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from ..models import Device, FlowDefinition, Organization
from ..schemas_config_exchange import ExportBundle
from ..tenancy import current_org_id
from .sync.operations.errors import InvalidPayloadError
from .sync.serialization.adapters.flow import _device_default_fields
from .sync.serialization.adapters.portable_refs import (
    LOCAL_INVENTORY,
    DeviceRef,
    parse_device_ref,
)
from .sync.serialization.layouts.single_yaml import dump_export_bundle, export_bundle_data

TransferReason = Literal["selected", "required", "attached"]

REASON_SELECTED: TransferReason = "selected"
REASON_REQUIRED: TransferReason = "required"
REASON_ATTACHED: TransferReason = "attached"

# The sections ``_Builder`` reads. Secrets are not among them: exporting those reads
# every one from its backend, and a bundle only lists the references it holds.
_TRANSFER_FAMILIES = frozenset(
    {
        PlatformSyncResourceFamily.SITE,
        PlatformSyncResourceFamily.DEVICE,
        PlatformSyncResourceFamily.VARIABLE,
        PlatformSyncResourceFamily.NOTIFICATION_DESTINATION,
        PlatformSyncResourceFamily.FLOW,
        PlatformSyncResourceFamily.SCHEDULE,
        PlatformSyncResourceFamily.WEBHOOK_ENDPOINT,
        PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION,
    }
)

_RUN_FLOW_HANDLER = "flow.run"
_NOTIFY_HANDLER = "flow.notify"
_FLOW_GIT_FIELDS = ("git_repository", "git_path", "git_branch", "sync_mode", "auto_commit")
_ATTACHMENT_GIT_FIELDS = ("git_repository", "git_file_path")

_VAR_REF_RE = re.compile(r"\bvars\.([A-Za-z_][A-Za-z0-9_]*)")
_SECRET_REF_RE = re.compile(r"secret\(\s*(['\"])([^'\"]+)\1\s*\)")


@dataclass(frozen=True)
class TransferItem:
    """One object in a transfer bundle and why it is there."""

    section: str
    name: str
    reason: TransferReason


@dataclass
class TransferBundle:
    """A bundle ready for the import preview, with what it holds and what to check."""

    source_organization: str
    target_organization: str
    yaml_content: str
    items: list[TransferItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def _organization(db: AsyncSession, slug: str, *, role: str) -> Organization:
    org = await db.scalar(select(Organization).where(Organization.slug == slug))
    if org is None:
        raise InvalidPayloadError(
            f"The {role} organization '{slug}' does not exist",
            detail={"organization": slug, "role": role},
        )
    return org


async def _export_organization(db: AsyncSession, org: Organization) -> dict[str, Any]:
    """What a transfer may take from ``org``, whatever organization the request resolved to."""
    token = current_org_id.set(org.id)
    try:
        # A webhook endpoint whose flow is gone belongs to no flow, so it can
        # never be in the bundle and must not stop the copy.
        return await export_bundle_data(db, _TRANSFER_FAMILIES, skip_unlinked_webhooks=True)
    finally:
        current_org_id.reset(token)


async def list_transfer_flows(db: AsyncSession, organization: str) -> list[dict[str, Any]]:
    """Name and description of each flow in ``organization``, by name."""
    org = await _organization(db, organization, role="source")
    token = current_org_id.set(org.id)
    try:
        rows = (
            await db.execute(
                select(FlowDefinition.name, FlowDefinition.description)
                .where(FlowDefinition.deleted_at.is_(None), FlowDefinition.org_id == org.id)
                .order_by(FlowDefinition.name.asc(), FlowDefinition.version.desc())
            )
        ).all()
    finally:
        current_org_id.reset(token)
    flows: dict[str, dict[str, Any]] = {}
    for name, description in rows:
        flows.setdefault(name, {"name": name, "description": description})
    return list(flows.values())


def _strings(value: Any) -> list[str]:
    """Every string inside ``value``, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


def _map_strings(value: Any, fn: Any) -> Any:
    """``value`` with ``fn`` applied to every string value (keys are left alone)."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_strings(item, fn) for item in value]
    return value


def _nodes(flow: dict[str, Any]) -> list[dict[str, Any]]:
    definition = flow.get("definition")
    graph = definition.get("graph") if isinstance(definition, dict) else None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _node_label(node: dict[str, Any]) -> str:
    return str(node.get("name") or node.get("id") or "?")


def _settings(node: dict[str, Any]) -> list[dict[str, Any]]:
    """The node's ``config`` and ``params`` maps; a step reads both."""
    return [node[key] for key in ("config", "params") if isinstance(node.get(key), dict)]


class _Builder:
    """Collects the closure of the picked flows over one exported organization."""

    def __init__(self, data: dict[str, Any], *, source: Organization, target: Organization):
        self.data = data
        self.source = source
        self.target = target
        self.warnings: list[str] = []
        self.reasons: dict[tuple[str, str], TransferReason] = {}
        self.flows_by_name = {f["name"]: f for f in self._section("flows")}
        # Children before parents, so a flow.run step finds its flow on import.
        self.flow_order: list[str] = []
        self.flow_name_by_id: dict[str, str] = {}
        self.target_device_names: set[str] = set()
        # Of those, the ones in the target's built-in local inventory.
        self.target_local_device_names: set[str] = set()
        self.destination_names = {d["name"] for d in self._section("notification_destinations")}

    def _section(self, name: str) -> list[dict[str, Any]]:
        return [item for item in self.data.get(name) or [] if isinstance(item, dict)]

    def _mark(self, section: str, name: str, reason: TransferReason) -> None:
        # The first reason wins, except that a pick always shows as one.
        key = (section, name)
        if key not in self.reasons or reason == REASON_SELECTED:
            self.reasons[key] = reason

    async def load_ids(self, db: AsyncSession) -> None:
        """Names behind the ids steps may hold in the source, and the target's devices."""
        token = current_org_id.set(self.source.id)
        try:
            for flow_id, name in (
                await db.execute(
                    select(FlowDefinition.id, FlowDefinition.name).where(
                        FlowDefinition.org_id == self.source.id,
                        FlowDefinition.deleted_at.is_(None),
                    )
                )
            ).all():
                self.flow_name_by_id[str(flow_id)] = name
        finally:
            current_org_id.reset(token)
        token = current_org_id.set(self.target.id)
        try:
            rows = (
                await db.execute(
                    select(Device.name, Device.provider_id).where(
                        Device.org_id == self.target.id, Device.deleted_at.is_(None)
                    )
                )
            ).all()
            self.target_device_names = {row.name for row in rows}
            self.target_local_device_names = {
                row.name for row in rows if row.provider_id == LOCAL_INVENTORY
            }
        finally:
            current_org_id.reset(token)

    def add_flow(self, name: str, reason: TransferReason, *, path: tuple[str, ...] = ()) -> None:
        """Take ``name`` and, first, every flow its ``flow.run`` steps start."""
        self._mark("flows", name, reason)
        if name in self.flow_order or name in path:
            return
        flow = self.flows_by_name[name]
        for node in _nodes(flow):
            if node.get("handler") == _RUN_FLOW_HANDLER:
                child = self._portable_child(name, node)
                if child is not None:
                    self.add_flow(child, REASON_REQUIRED, path=(*path, name))
            elif node.get("handler") == _NOTIFY_HANDLER:
                self._notify_step(name, node)
        if name not in self.flow_order:
            self.flow_order.append(name)

    def _portable_child(self, flow_name: str, node: dict[str, Any]) -> str | None:
        """Make a ``flow.run`` step name its child flow, and return that name.

        A ``flow_id`` is a row in the source organization; the bundle carries
        the flow's name instead, which the step resolves when it runs. A
        pinned version goes with it: version numbers start again in the target.
        """
        child: str | None = None
        for settings in _settings(node):
            raw_id = settings.get("flow_id")
            if isinstance(raw_id, str) and raw_id.strip():
                resolved = self.flow_name_by_id.get(_canonical_uuid(raw_id))
                if resolved is None:
                    continue
                settings.pop("flow_id")
                settings["flow_name"] = resolved
            raw_name = settings.get("flow_name")
            if isinstance(raw_name, str) and raw_name.strip():
                child = raw_name.strip()
        # The pin may sit in the other map than the name: a step reads both.
        pinned = [settings.pop("version", None) for settings in _settings(node)]
        if child is not None and any(version is not None for version in pinned):
            self.warnings.append(
                f"Flow '{flow_name}', step '{_node_label(node)}': the pinned version "
                f"of '{child}' is dropped, because versions are numbered again in "
                f"'{self.target.slug}'. The step runs the newest version there."
            )
        if child is None:
            self.warnings.append(
                f"Flow '{flow_name}', step '{_node_label(node)}': the flow it starts could "
                f"not be found in '{self.source.slug}', so it is not copied. Select the flow "
                f"again in '{self.target.slug}'."
            )
            return None
        if child not in self.flows_by_name:
            self.warnings.append(
                f"Flow '{flow_name}', step '{_node_label(node)}': flow '{child}' does not "
                f"exist in '{self.source.slug}', so it is not copied."
            )
            return None
        return child

    def _notify_step(self, flow_name: str, node: dict[str, Any]) -> None:
        """Bring the destination a notify step names.

        The export writes the destination's name where the database holds its
        id, and the import resolves the name in the target, so the copied step
        notifies the copied destination with nothing to set by hand.
        """
        for settings in _settings(node):
            value = settings.get("destination_id")
            if not isinstance(value, str) or not value.strip():
                continue
            if value.strip() in self.destination_names:
                self._mark("notification_destinations", value.strip(), REASON_REQUIRED)
                continue
            # An id the export could not name: the destination is gone. It must
            # not travel, or the step would be left pointing into the source.
            settings["destination_id"] = ""
            self.warnings.append(
                f"Flow '{flow_name}', step '{_node_label(node)}': its notification "
                f"destination no longer exists in '{self.source.slug}', so the copy names "
                f"none. Select a destination in '{self.target.slug}' before the flow runs."
            )

    def add_attached(self) -> None:
        """Schedules, webhooks and subscriptions of the taken flows."""
        for section in ("schedules", "webhooks"):
            for item in self._section(section):
                if item.get("flow") in self.flow_order:
                    self._mark(section, item["name"], REASON_ATTACHED)
        for item in self._section("flow_subscriptions"):
            if item.get("flow") in self.flow_order:
                self._mark("flow_subscriptions", _subscription_name(item), REASON_ATTACHED)
                self._mark("notification_destinations", item["destination"], REASON_REQUIRED)
        for name in self.flow_order:
            for embedded in self.flows_by_name[name].get("notifications") or []:
                if isinstance(embedded, dict) and embedded.get("destination"):
                    self._mark(
                        "notification_destinations", embedded["destination"], REASON_REQUIRED
                    )

    def add_targets(self, *, update_existing: bool) -> None:
        """Devices the taken flows preselect and the taken schedules target.

        A device the target lacks comes along, with its site and the sites
        above it, so the flow or schedule works as soon as it is imported. One
        the target already has is used as it stands there, unless
        ``update_existing`` asks for the source's version to replace it.
        """
        devices = {d["name"]: d for d in self._section("devices")}
        site_paths = {_site_path(s) for s in self._section("sites")}
        # Keyed by reference: a local r1 and a provider's r1 are different devices.
        wanted: dict[DeviceRef, str] = {}
        for name in self.flow_order:
            definition = self.flows_by_name[name].get("definition")
            if isinstance(definition, dict):
                for _field_id, data in _device_default_fields(definition):
                    for value in data["default_value"]:
                        ref = parse_device_ref(value)
                        if ref is not None:
                            wanted.setdefault(ref, f"flow '{name}'")
        for schedule in self._section("schedules"):
            if ("schedules", schedule["name"]) not in self.reasons:
                continue
            targets = schedule.get("related_targets")
            if not isinstance(targets, dict):
                continue
            for role, names in list(targets.items()):
                kept = []
                for value in names if isinstance(names, list) else []:
                    ref = parse_device_ref(value)
                    if ref is None or (isinstance(value, str) and _is_uuid(value)):
                        # A bare id the export could not name: the device is gone.
                        self.warnings.append(
                            f"Schedule '{schedule['name']}': a target device no longer "
                            f"exists in '{self.source.slug}' and is left out."
                        )
                        continue
                    kept.append(value)
                    wanted.setdefault(ref, f"schedule '{schedule['name']}'")
                targets[role] = kept
        for ref, user in wanted.items():
            device_name = ref.name
            local = ref.inventory == LOCAL_INVENTORY
            # A local device counts as present only in the target's local
            # inventory: a provider's device of that name is another device.
            in_target = device_name in (
                self.target_local_device_names if local else self.target_device_names
            )
            # Only local devices travel; the source exports no other.
            device = devices.get(device_name) if local or ref.inventory is None else None
            if device is None:
                if not in_target:
                    self.warnings.append(
                        f"Device '{device_name}', a target of {user}, comes from an inventory "
                        f"provider and is not copied. It does not exist in "
                        f"'{self.target.slug}', so the copy is imported without it."
                    )
                continue
            if in_target and not update_existing:
                continue
            self._mark("devices", device_name, REASON_REQUIRED)
            segments = str(device.get("site") or "").split("/")
            for depth in range(1, len(segments) + 1):
                path = "/".join(segments[:depth])
                if path in site_paths:
                    self._mark("sites", path, REASON_REQUIRED)

    def add_variables(self) -> None:
        """Variables named as ``vars.NAME`` by anything taken, until none is new."""
        variables = {v["name"]: v for v in self._section("variables")}
        while True:
            found = {
                name
                for text in _strings(self._taken())
                for name in _VAR_REF_RE.findall(text)
                if name in variables and ("variables", name) not in self.reasons
            }
            if not found:
                return
            for name in found:
                self._mark("variables", name, REASON_REQUIRED)

    def _taken(self) -> dict[str, list[dict[str, Any]]]:
        """The sections of the bundle, holding only what was taken, in export order."""
        taken: dict[str, list[dict[str, Any]]] = {
            "flows": [self.flows_by_name[name] for name in self.flow_order],
            "flow_attachments": [
                a for a in self._section("flow_attachments") if a.get("flow") in self.flow_order
            ],
        }
        keys = {
            "sites": _site_path,
            "devices": lambda item: item["name"],
            "variables": lambda item: item["name"],
            "notification_destinations": lambda item: item["name"],
            "schedules": lambda item: item["name"],
            "webhooks": lambda item: item["name"],
            "flow_subscriptions": _subscription_name,
        }
        for section, key in keys.items():
            taken[section] = [
                item for item in self._section(section) if (section, key(item)) in self.reasons
            ]
        return taken

    def finish(self, *, include_attached: bool) -> dict[str, Any]:
        """Return the bundle's sections, made fit for the target organization."""
        taken = self._taken()
        for flow in taken["flows"]:
            if flow.get("git_repository"):
                self.warnings.append(
                    f"Flow '{flow['name']}' is linked to Git repository "
                    f"'{flow['git_repository']}'. The copy is not linked: two flows must not "
                    "write the same file."
                )
            for key in _FLOW_GIT_FIELDS:
                flow.pop(key, None)
            if not include_attached:
                flow.pop("notifications", None)
        for attachment in taken["flow_attachments"]:
            self._mark(
                "flow_attachments",
                f"{attachment['flow']}/{attachment['filename']}",
                REASON_REQUIRED,
            )
            for key in _ATTACHMENT_GIT_FIELDS:
                attachment.pop(key, None)
        for webhook in taken["webhooks"]:
            if webhook.pop("flow_version", None) is not None:
                self.warnings.append(
                    f"Webhook endpoint '{webhook['name']}': the pinned flow version is "
                    f"dropped, because versions are numbered again in '{self.target.slug}'. "
                    "The endpoint runs the newest version there."
                )
        if taken["schedules"]:
            self.warnings.append(
                "Schedules arrive turned off. Turn them on in "
                f"'{self.target.slug}' after you have checked them."
            )
        if taken["webhooks"]:
            self.warnings.append(
                f"Webhook endpoints get a new URL in '{self.target.slug}'. Read it there "
                "after the import and update the systems that call it."
            )
        return self._retarget_secrets({k: v for k, v in taken.items() if v})

    def _retarget_secrets(self, sections: dict[str, Any]) -> dict[str, Any]:
        """Point ``orgs/<source>/`` secret paths at the target, and list every secret."""
        own = re.compile(
            r"(://(?i:orgs)/)" + re.escape(self.source.slug) + r"(?=/)",
        )
        refs: set[str] = set()

        def retarget(match: re.Match[str]) -> str:
            path = own.sub(lambda m: m.group(1) + self.target.slug, match.group(2), count=1)
            refs.add(path)
            return match.group(0).replace(match.group(2), path)

        result = _map_strings(sections, lambda text: _SECRET_REF_RE.sub(retarget, text))
        for webhook in result.get("webhooks", []):
            if webhook.get("secret_ref"):
                refs.add(str(webhook["secret_ref"]))
        if refs:
            self.warnings.append(
                f"Secrets are not copied. These must exist in '{self.target.slug}' before "
                "the copied objects can use them: " + ", ".join(sorted(refs))
            )
        return result

    def items(self) -> list[TransferItem]:
        """Every object in the bundle, picks first, then by section and name."""
        order = {REASON_SELECTED: 0, REASON_REQUIRED: 1, REASON_ATTACHED: 2}
        return [
            TransferItem(section=section, name=name, reason=reason)
            for (section, name), reason in sorted(
                self.reasons.items(), key=lambda kv: (order[kv[1]], kv[0])
            )
        ]


def _is_uuid(value: object) -> bool:
    try:
        UUID(str(value).strip())
    except ValueError:
        return False
    return True


def _canonical_uuid(raw: str) -> str:
    try:
        return str(UUID(raw.strip()))
    except ValueError:
        return raw.strip()


def _site_path(site: dict[str, Any]) -> str:
    parent = site.get("parent")
    return f"{parent}/{site['name']}" if parent else str(site["name"])


def _subscription_name(item: dict[str, Any]) -> str:
    return f"{item.get('flow')} → {item.get('destination')} ({item.get('event')})"


async def build_transfer_bundle(
    db: AsyncSession,
    *,
    source_organization: str,
    target_organization: str,
    flows: list[str],
    include_attached: bool = False,
    include_targets: bool = False,
) -> TransferBundle:
    """Build the bundle that copies ``flows`` from the source to the target organization.

    Read-only: the bundle is returned for the import preview, which is where
    the caller sees what would be created or updated in the target.

    Raises:
        InvalidPayloadError: An organization or a picked flow does not exist,
            or the source and the target are the same organization.
    """
    source = await _organization(db, source_organization, role="source")
    target = await _organization(db, target_organization, role="target")
    if source.id == target.id:
        raise InvalidPayloadError("The source and the target organization must differ")

    data = await _export_organization(db, source)
    builder = _Builder(data, source=source, target=target)
    picked = list(dict.fromkeys(name.strip() for name in flows if name.strip()))
    missing = [name for name in picked if name not in builder.flows_by_name]
    if not picked or missing:
        raise InvalidPayloadError(
            f"Flows not found in '{source.slug}': {', '.join(missing)}"
            if missing
            else "Pick at least one flow to copy",
            detail={"flows": missing},
        )

    await builder.load_ids(db)
    for name in picked:
        builder.add_flow(name, REASON_SELECTED)
    if include_attached:
        builder.add_attached()
    builder.add_targets(update_existing=include_targets)
    builder.add_variables()
    sections = builder.finish(include_attached=include_attached)

    bundle = ExportBundle.model_validate(
        {
            "schema_version": data.get("schema_version"),
            "exported_at": data.get("exported_at"),
            "organization": target.slug,
            **sections,
            "flow_defaults": data.get("flow_defaults"),
        }
    )
    yaml_content = dump_export_bundle(bundle)
    return TransferBundle(
        source_organization=source.slug,
        target_organization=target.slug,
        yaml_content=yaml_content,
        items=builder.items(),
        warnings=builder.warnings,
    )
