# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Reusable service for the single-YAML Configuration Exchange layout."""

import logging
from collections.abc import Awaitable, Callable, Mapping, Set
from datetime import UTC, datetime
from enum import Enum
from typing import Any, cast

import yaml
from pydantic import ValidationError
from pydantic_core import ErrorDetails
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    PlatformSyncChangeKind,
    PlatformSyncResourceFamily,
)
from packages.core.settings import get_settings

from .....models import (
    Device,
    FlowDefinition,
    Organization,
    OrgIdpMapping,
    OrgMembership,
    PermissionActionOverride,
    PermissionOverride,
    PermissionStepUpOverride,
    PlatformSettingOverride,
    SecretBackend,
    Site,
    User,
)
from .....schemas import display_name_error
from .....schemas_config_exchange import (
    CURRENT_SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    EntityDiff,
    ExportBundle,
    FieldChange,
    FileRepositoryBundle,
    FlowAttachmentBundle,
    FlowNotificationSubscriptionBundle,
    GitRepositoryBundle,
    ImportBundle,
    ImportRequest,
    ImportResult,
    ImportSummary,
    InventoryProviderConfigBundle,
    NotificationDestinationBundle,
    OrganizationBundle,
    OrgIdpMappingBundle,
    OrgMemberBundle,
    PermissionActionOverrideBundle,
    PermissionOverrideBundle,
    PermissionStepUpOverrideBundle,
    PlatformSettingBundle,
    PlatformSyncProfileBundle,
    RegistryCredentialBundle,
    ScheduleBundle,
    SecretBackendBundle,
    SecretBundle,
    VariableBundle,
    WebhookEndpointBundle,
)
from .....tenancy import Unscoped, current_org_id
from ....egress_admission import (
    clamp_container_egress_for_import,
    refuse_host_access_additions_for_import,
    refuse_host_access_attachment_changes_for_import,
)
from ....flow_serializer import (
    FLOW_DEFAULTS,
    deserialize_flow_definition,
    legacy_step_config_warnings,
)
from ....flow_versioning import (
    commit_flow_draft_snapshot,
    flow_draft_needs_commit,
    host_access_attachment_publication_steps,
)
from ..._shared.yaml_safe import YAML_NO_WRAP, load_bounded
from ...operations.errors import ExportBlockedError
from ..adapters import ADAPTER_REGISTRY
from ..adapters.common import reject_env_file_refs
from ..adapters.file_repository import FileRepositoryAdapter
from ..adapters.flow import (
    FlowAdapter,
    FlowAttachmentPayload,
    PendingDefaultTargets,
    UnresolvedDefaultTargets,
    unresolved_flow_references,
)
from ..adapters.inventory_provider_config import InventoryProviderConfigAdapter
from ..adapters.portable_refs import LOCAL_INVENTORY, file_id_lists
from ..adapters.schedule import ScheduleAdapter, unresolved_schedule_targets
from ..adapters.secret import SecretAdapter
from ..adapters.site import normalize_site_path

_EXPORT_LOGGER = logging.getLogger("apps.api.routers.config_exchange.export")
_IMPORT_LOGGER = logging.getLogger("apps.api.routers.config_exchange.import")

# A whole-platform bundle carries every flow's attachments inline, so the cap
# is generous; it bounds the parse, the alias limit bounds what it builds.
MAX_BUNDLE_BYTES = 256 * 1024 * 1024

# Asked before each write to an access section: may the caller make it through
# the direct route ``(method, path)``? See :func:`import_single_yaml`.
MayChangeAccess = Callable[[str, str], Awaitable[bool]]

_OVERRIDE_ROUTES: dict[PlatformSyncResourceFamily, tuple[str, str]] = {
    PlatformSyncResourceFamily.PERMISSION_OVERRIDE: ("PUT", "/settings/permissions/override"),
    PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE: (
        "PUT",
        "/settings/permissions/actions/override",
    ),
    PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE: (
        "PUT",
        "/settings/permissions/actions/step-up",
    ),
    # The concrete path names the setting: see _override_change_route.
    PlatformSyncResourceFamily.PLATFORM_SETTING: ("PUT", "/settings/platform-configuration/{key}"),
}

_SINGLE_YAML_APPLY_ORDER: tuple[PlatformSyncResourceFamily, ...] = (
    # Do not rely on enum or adapter-registry order here. Single-YAML imports
    # apply resources in dependency order so references resolve deterministically.
    PlatformSyncResourceFamily.SECRET_BACKEND,
    PlatformSyncResourceFamily.SECRET,
    PlatformSyncResourceFamily.FILE_REPOSITORY,
    # Registry credentials reference secrets only; nothing references them.
    PlatformSyncResourceFamily.REGISTRY_CREDENTIAL,
    PlatformSyncResourceFamily.SITE,
    # Devices apply before flows so a flow's preselected device-target defaults
    # resolve to existing device ids on import (devices depend only on sites).
    PlatformSyncResourceFamily.DEVICE,
    PlatformSyncResourceFamily.GIT_REPOSITORY,
    PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG,
    PlatformSyncResourceFamily.VARIABLE,
    PlatformSyncResourceFamily.NOTIFICATION_DESTINATION,
    PlatformSyncResourceFamily.FLOW,
    PlatformSyncResourceFamily.SCHEDULE,
    PlatformSyncResourceFamily.WEBHOOK_ENDPOINT,
    PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION,
    PlatformSyncResourceFamily.PERMISSION_OVERRIDE,
    PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE,
    PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE,
    # Platform settings reference nothing; nothing references them.
    PlatformSyncResourceFamily.PLATFORM_SETTING,
    # Platform sync profiles apply after git_repositories (they reference one by
    # name) — appended last since nothing else depends on them.
    PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE,
)


class _IndentedDumper(yaml.SafeDumper):
    """YAML dumper that indents list items under their parent key."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def _str_representer(dumper: yaml.Dumper, data: str) -> yaml.ScalarNode:
    """Use literal block style for multiline strings."""
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_IndentedDumper.add_representer(str, _str_representer)


def _route_validation_error(result: ImportResult, error: ErrorDetails) -> None:  # noqa: C901
    """Route a Pydantic validation error to the correct ImportSummary section."""
    loc = error.get("loc", ())
    msg = ".".join(str(x) for x in loc) + ": " + error["msg"]

    section_map: dict[str, str] = {
        "organizations": "organizations",
        "secrets": "secrets",
        "sites": "sites",
        "devices": "devices",
        "flows": "flows",
        "variables": "variables",
        "flow_attachments": "flow_attachments",
        "notification_destinations": "notification_destinations",
        "schedules": "schedules",
        "webhooks": "webhooks",
        "git_repositories": "git_repositories",
        "flow_subscriptions": "flow_subscriptions",
        "inventory_providers": "inventory_providers",
        "secret_backends": "secret_backends",
        "file_repositories": "file_repositories",
        "registry_credentials": "registry_credentials",
        "permission_overrides": "permission_overrides",
        "permission_action_overrides": "permission_action_overrides",
        "permission_step_up_overrides": "permission_step_up_overrides",
        "platform_settings": "platform_settings",
        "platform_sync_profiles": "platform_sync_profiles",
    }

    if loc:
        first = str(loc[0])
        if first in section_map:
            getattr(result, section_map[first]).errors.append(f"Validation error at {msg}")
            return

    # Fallback: top-level or unrecognized path. Keep global envelope failures
    # out of entity-specific summaries so diagnostics are not misrouted.
    result.warnings.append(f"Validation error at {msg}")


# Sections whose ``name`` is an identifier with a pattern of its own, not a
# human display name: variable names and provider slugs answer to stricter
# rules already and must not be measured against the display-name limits.
_IDENTIFIER_NAME_SECTIONS = frozenset({"variables", "inventory_providers"})


def _normalize_display_names(bundle: Any, result: ImportResult) -> None:
    """Hold bundle names to the rules the API's own endpoints enforce.

    Trims each name and rejects the ones ``DisplayName`` would refuse. Trimming
    is half the point, not a nicety: flow versioning picks the next version by
    exact name match, so an untrimmed name in a bundle would import as a second
    flow with a version history of its own.

    The bundle models cannot carry ``DisplayName`` themselves. The same classes
    serialize live rows on export, so a name stored under the old
    255-character limit still has to come back out; binding the rule here
    applies it to the import direction alone.

    Walks the envelope generically, so a section added later is covered without
    being listed anywhere. Errors are routed exactly like a Pydantic parse
    failure, landing in the per-section summary the caller already reads.
    """
    for section_name in type(bundle).model_fields:
        if section_name in _IDENTIFIER_NAME_SECTIONS:
            continue
        items = getattr(bundle, section_name, None)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            name = getattr(item, "name", None)
            if not isinstance(name, str):
                continue
            error = display_name_error(name)
            if error is not None:
                result.success = False
                _route_validation_error(
                    result,
                    cast(
                        "ErrorDetails",
                        {
                            "type": "value_error",
                            "loc": (section_name, index, "name"),
                            "msg": error,
                            "input": name,
                        },
                    ),
                )
                continue
            trimmed = name.strip()
            if trimmed != name:
                item.name = trimmed


def _summary_attr_for_family(family: PlatformSyncResourceFamily, *, model: Any) -> str | None:
    # Keep public ImportResult section names decoupled from adapter family values.
    mapping = {
        PlatformSyncResourceFamily.SECRET: "secrets",
        PlatformSyncResourceFamily.SITE: "sites",
        PlatformSyncResourceFamily.DEVICE: "devices",
        PlatformSyncResourceFamily.FLOW: "flows",
        PlatformSyncResourceFamily.VARIABLE: "variables",
        PlatformSyncResourceFamily.NOTIFICATION_DESTINATION: "notification_destinations",
        PlatformSyncResourceFamily.SCHEDULE: "schedules",
        PlatformSyncResourceFamily.WEBHOOK_ENDPOINT: "webhooks",
        PlatformSyncResourceFamily.GIT_REPOSITORY: "git_repositories",
        PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION: "flow_subscriptions",
        PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG: "inventory_providers",
        PlatformSyncResourceFamily.SECRET_BACKEND: "secret_backends",
        PlatformSyncResourceFamily.FILE_REPOSITORY: "file_repositories",
        PlatformSyncResourceFamily.REGISTRY_CREDENTIAL: "registry_credentials",
        PlatformSyncResourceFamily.PERMISSION_OVERRIDE: "permission_overrides",
        PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE: "permission_action_overrides",
        PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE: "permission_step_up_overrides",
        PlatformSyncResourceFamily.PLATFORM_SETTING: "platform_settings",
        PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE: "platform_sync_profiles",
    }

    if family == PlatformSyncResourceFamily.FLOW and isinstance(model, FlowAttachmentPayload):
        return "flow_attachments"

    return mapping.get(family)


def _canonical_model_dump(model: Any) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    if isinstance(model, dict):
        return model
    raise TypeError("Expected pydantic model or dict payload")


def _import_model_dump(model: Any) -> dict[str, Any]:
    """Dump import payloads while preserving only explicitly supplied nulls.

    ``exclude_none=True`` alone loses explicit YAML nulls, so fields could not
    be cleared. A plain ``model_dump()`` goes too far and treats omitted
    optional fields as intentional nulls. This keeps desired-state defaults
    while preserving only nulls that were present in the input bundle.
    """
    dumped = model.model_dump(mode="python", exclude_none=True)
    fields_set = getattr(model, "model_fields_set", set())
    model_fields = getattr(type(model), "model_fields", {})
    for field_name in fields_set:
        if field_name in model_fields and getattr(model, field_name) is None:
            dumped[field_name] = None
    return dumped


def _jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _jsonable(val) for key, val in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _webhook_import_warning(
    display_name: str, payload_dump: dict[str, Any], *, created: bool
) -> str | None:
    """Describe what an imported webhook endpoint still needs from an operator.

    A bundle never carries a path token, so a newly created endpoint is
    assigned one and its URL differs from the source instance; an updated
    endpoint keeps the token it has. Authentication is only carried when the
    bundle names a secret: without one, both auth modes reject every delivery,
    so that case is spelled out on create and update alike. An update that
    names a secret needs nothing from anyone and gets no warning.
    """
    secret_ref = payload_dump.get("secret_ref")
    has_secret = isinstance(secret_ref, str) and bool(secret_ref.strip())
    if has_secret:
        if not created:
            return None
        return (
            f"Webhook '{display_name}': path token assigned on import, so the endpoint "
            "URL differs from the source instance."
        )
    token_note = " The path token is assigned on import." if created else " The path token is kept."
    return (
        f"Webhook '{display_name}': no secret_ref, so its authentication is unconfigured "
        "and deliveries are rejected. Select a secret on the endpoint, or add "
        "'secret_ref: <secret name>' to the bundle." + token_note
    )


def _natural_key_and_display_name(
    family: PlatformSyncResourceFamily,
    model: Any,
    payload_dump: dict[str, Any],
) -> tuple[str, str]:
    """Return adapter natural key + single-YAML result display name."""
    if family == PlatformSyncResourceFamily.FLOW and isinstance(model, FlowAttachmentPayload):
        flow_name = str(payload_dump.get("flow") or model.flow).strip()
        filename = str(payload_dump.get("filename") or model.filename).strip()
        natural_key = f"{flow_name}/attachments/{filename}"
        return natural_key, f"{flow_name}/{filename}"

    if family == PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION:
        flow_name = str(payload_dump.get("flow") or "").strip()
        destination_name = str(payload_dump.get("destination") or "").strip()
        event = str(payload_dump.get("event") or "").strip()
        natural_key = f"{flow_name}:{destination_name}:{event}"
        return natural_key, f"{flow_name}/{destination_name}/{event}"

    name = str(payload_dump.get("name") or "").strip()
    if family == PlatformSyncResourceFamily.SITE:
        # Same normalization the site adapter resolves ``parent`` with, so the
        # key naming this site and the key it hangs itself under agree.
        parent_path = normalize_site_path(payload_dump.get("parent"))
        if parent_path:
            site_path = "/".join(part for part in (parent_path, name) if part)
            return site_path, site_path

    if family == PlatformSyncResourceFamily.SECRET_BACKEND:
        tag = str(payload_dump.get("tag") or "").strip()
        if tag:
            return tag, tag

    if family == PlatformSyncResourceFamily.PERMISSION_OVERRIDE:
        method = str(payload_dump.get("method") or "").strip().upper()
        path = str(payload_dump.get("path") or "").strip()
        if method and path:
            natural_key = f"{method} {path}"
            return natural_key, natural_key

    if family in (
        PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE,
        PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE,
    ):
        action = str(payload_dump.get("action") or "").strip()
        if action:
            return action, action

    if family == PlatformSyncResourceFamily.PLATFORM_SETTING:
        key = str(payload_dump.get("key") or "").strip()
        if key:
            return key, key

    if family == PlatformSyncResourceFamily.REGISTRY_CREDENTIAL:
        # One credential per registry host: the host is the key.
        host = str(payload_dump.get("host") or "").strip().lower()
        if host:
            return host, host

    if name:
        return name, name

    raise ValueError("Missing natural key payload field")


def _flow_name_from_validated_model(model: Any) -> str | None:
    """Return the owning flow name for a flow definition or attachment payload."""
    raw_name = (
        getattr(model, "flow", None)
        if isinstance(model, FlowAttachmentPayload)
        else getattr(model, "name", None)
    )
    if not isinstance(raw_name, str):
        return None
    flow_name = raw_name.strip()
    return flow_name or None


async def _latest_live_flow(db: AsyncSession, flow_name: str) -> FlowDefinition | None:
    """The newest non-deleted flow named ``flow_name``, as the import resolves it."""
    return (
        await db.execute(
            select(FlowDefinition)
            .where(FlowDefinition.name == flow_name, FlowDefinition.deleted_at.is_(None))
            .order_by(FlowDefinition.version.desc(), FlowDefinition.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _unpublished_draft_warning(flow_name: str, steps: list[str]) -> str:
    return (
        f"Flow '{flow_name}': not committed, because its draft changes attachments that "
        f"only an admin may publish ({'; '.join(steps)}). An admin can commit it."
    )


async def _commit_imported_flow_drafts(
    db: AsyncSession,
    *,
    flow_names: set[str],
    created_by: str | None,
    allow_host_access: bool = False,
    warnings: list[str] | None = None,
) -> None:
    """Commit imported flow drafts so runs/schedules can execute them.

    Without ``allow_host_access`` (the import was not requested by an admin),
    a draft that changes attachments a host-access step mounts is left
    uncommitted, as ``POST /flows/{id}/commit`` would refuse it, and a line
    in ``warnings`` says so.
    """
    if not flow_names:
        return

    rows = (
        (
            await db.execute(
                select(FlowDefinition)
                .where(
                    FlowDefinition.name.in_(flow_names),
                    FlowDefinition.deleted_at.is_(None),
                )
                .order_by(
                    FlowDefinition.name.asc(),
                    FlowDefinition.version.desc(),
                    FlowDefinition.created_at.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    latest_by_name: dict[str, FlowDefinition] = {}
    for flow in rows:
        latest_by_name.setdefault(flow.name, flow)

    for flow_name in sorted(flow_names):
        flow = latest_by_name.get(flow_name)
        if flow is None:
            continue
        if await flow_draft_needs_commit(db, flow):
            if not allow_host_access:
                steps = await host_access_attachment_publication_steps(db, flow)
                if steps:
                    if warnings is not None:
                        warnings.append(_unpublished_draft_warning(flow_name, steps))
                    continue
            await commit_flow_draft_snapshot(
                db,
                flow,
                message="Imported via Configuration Exchange",
                created_by=created_by,
            )


def _normalize_for_diff(
    model: Any,
    *,
    family: PlatformSyncResourceFamily | None = None,
) -> dict[str, Any]:
    payload = _canonical_model_dump(model)
    if "kind" in payload and not isinstance(model, FlowAttachmentPayload):
        payload.pop("kind", None)
    if family == PlatformSyncResourceFamily.SECRET:
        values = payload.pop("values", None)
        key_names = list(payload.get("keys") or [])
        if isinstance(values, dict):
            key_names.extend(values.keys())
        payload["keys"] = _jsonable(sorted({str(key) for key in key_names if str(key)}))
        payload["values"] = "<redacted>"
        payload.pop("last_rotated_at", None)
        payload.pop("backend_ref", None)
        payload.pop("backend_scheme", None)
        payload.pop("backend_name", None)
    if family == PlatformSyncResourceFamily.FLOW:
        # A step file is the same target whatever its checksum was when the
        # bundle was written: after an import that accepted other contents,
        # the next export carries the file's own checksum, and the same
        # bundle must not read as a change on every import.
        for items in file_id_lists(payload):
            for item in items:
                if isinstance(item, dict):
                    item.pop("sha256", None)
    if family == PlatformSyncResourceFamily.FILE_REPOSITORY:
        _normalize_catalog_for_diff(payload)
    return _jsonable(payload)


def _normalize_catalog_for_diff(payload: dict[str, Any]) -> None:
    """Put a file repository's catalog in one canonical shape, in place.

    Entries are ordered by object key and folders by path; a file's folder is
    written as the import stores it (no empty segments). An empty list means
    the same as none: the import leaves the catalog alone either way.
    """
    files = payload.get("files")
    if isinstance(files, list) and files:
        for entry in files:
            if isinstance(entry, dict):
                folder = entry.get("folder_path")
                folder = (
                    "/".join(part for part in folder.split("/") if part)
                    if isinstance(folder, str)
                    else ""
                )
                entry["folder_path"] = folder or None
        # A key listed twice is one row on import, the last entry winning.
        by_key = {str(entry.get("object_key")): entry for entry in files if isinstance(entry, dict)}
        payload["files"] = [by_key[key] for key in sorted(by_key)]
    else:
        payload["files"] = None
    folders = payload.get("folders")
    if isinstance(folders, list) and folders:
        payload["folders"] = (
            sorted(
                {"/".join(part for part in str(path).split("/") if part) for path in folders} - {""}
            )
            or None
        )
    else:
        payload["folders"] = None


def _scope_catalog_to_desired(
    desired: dict[str, Any], live: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Narrow a live file repository's catalog to what the bundle speaks about.

    An import only adds or updates the catalog entries and folders a bundle
    lists and never removes the others, so the live files and folders the
    bundle does not name are no difference. A bundle without a catalog leaves
    the live one out of the comparison entirely.
    """
    if live is None:
        return None
    scoped = dict(live)
    desired_files = desired.get("files")
    if desired_files:
        wanted = {
            entry.get("object_key"): entry for entry in desired_files if isinstance(entry, dict)
        }
        kept = []
        for entry in live.get("files") or []:
            if not isinstance(entry, dict) or entry.get("object_key") not in wanted:
                continue
            # A field the bundle's entry leaves out keeps the live value on
            # import, so it is no difference either.
            entry = dict(entry)
            for field in ("md5", "sha512", "tags", "attributes"):
                if wanted[entry["object_key"]].get(field) is None:
                    entry[field] = None
            kept.append(entry)
        scoped["files"] = kept or None
    else:
        scoped["files"] = None
    desired_folders = desired.get("folders")
    if desired_folders:
        wanted = set(desired_folders)
        scoped["folders"] = [path for path in live.get("folders") or [] if path in wanted] or None
    else:
        scoped["folders"] = None
    return scoped


def _diff_payloads(
    *,
    display_name: str,
    desired: dict[str, Any],
    live: dict[str, Any] | None,
) -> tuple[PlatformSyncChangeKind, EntityDiff | None]:
    if live is None:
        return (
            PlatformSyncChangeKind.CREATE,
            EntityDiff(name=display_name, action="create"),
        )

    changed_fields = [
        field
        for field in sorted(set(desired) | set(live))
        if _jsonable(desired.get(field)) != _jsonable(live.get(field))
    ]
    if not changed_fields:
        return PlatformSyncChangeKind.NOOP, None

    field_changes = [
        FieldChange(
            field=field,
            old=_jsonable(live.get(field)),
            new=_jsonable(desired.get(field)),
        )
        for field in changed_fields
    ]
    return (
        PlatformSyncChangeKind.UPDATE,
        EntityDiff(
            name=display_name,
            action="update",
            fields=changed_fields,
            field_changes=field_changes,
        ),
    )


#: What to load of each family: the names in question, or ``None`` for all of it.
_LiveScope = Mapping[PlatformSyncResourceFamily, Set[str] | None]


def _live_scope(
    family_payloads: dict[PlatformSyncResourceFamily, list[dict[str, Any]]],
) -> _LiveScope:
    """The live state an import of ``family_payloads`` compares against.

    A family is compared within itself only, so the families a bundle leaves out
    are not needed. Of the two that are costly to load, only the entries the
    bundle names are: a secret costs a read from its backend, a flow the
    translation of its whole definition. An attachment is checked against its
    flow's definition, so it names that flow.
    """
    scope: dict[PlatformSyncResourceFamily, Set[str] | None] = {
        family: None for family, payloads in family_payloads.items() if payloads
    }
    for family, fields in (
        (PlatformSyncResourceFamily.SECRET, ("name",)),
        (PlatformSyncResourceFamily.FLOW, ("name", "flow")),
    ):
        if family in scope:
            scope[family] = {
                value.strip()
                for payload in family_payloads[family]
                for field in fields
                if isinstance(value := payload.get(field), str)
            }
    return scope


async def _load_live_payload_maps(
    db: AsyncSession,
    scope: _LiveScope,
    *,
    include_file_catalog: bool = True,
) -> dict[PlatformSyncResourceFamily, dict[str, dict[str, Any]]]:
    """Load the live state in ``scope`` normalized through the single-YAML contract.

    Platform-sync adapter export payloads include implementation-only fields
    (for example webhook path tokens or attachment hashes).
    The single-YAML importer must compare against the public contract instead,
    otherwise idempotent imports become phantom updates. The live state is
    therefore exported and read back as a bundle, as an export and a re-import
    would, only without writing it out as YAML text (:func:`_as_read_back`).

    The live file catalog is included, so a bundle's catalog entries compare
    against the files a repository holds (``_scope_catalog_to_desired``);
    a caller that compares other families only can leave it out.
    """
    if not scope:
        return {}
    export_bundle = await _build_export_bundle(
        db, scope=scope, include_file_catalog=include_file_catalog
    )
    live_payloads = _to_import_payloads(
        ImportBundle.model_validate(_as_read_back(_export_data(export_bundle))),
        force_schedule_disabled=False,
    )
    live_maps: dict[PlatformSyncResourceFamily, dict[str, dict[str, Any]]] = {}

    for family, payload_items in live_payloads.items():
        adapter = ADAPTER_REGISTRY.get(family)
        if adapter is None:
            continue

        by_key: dict[str, dict[str, Any]] = {}
        for payload in payload_items:
            model = adapter.validate(payload)
            payload_dump = _canonical_model_dump(model)
            natural_key, _display_name = _natural_key_and_display_name(family, model, payload_dump)
            by_key[natural_key] = _normalize_for_diff(model, family=family)
        live_maps[family] = by_key

    return live_maps


async def _site_keys(db: AsyncSession) -> set[str]:
    """The path and the name of every live site, the keys a device's ``site`` resolves by."""
    from ..adapters.site import SiteAdapter

    sites = (await db.execute(select(Site).where(Site.deleted_at.is_(None)))).scalars().all()
    by_id = {site.id: site for site in sites}
    adapter = SiteAdapter()
    return {adapter.build_site_path(site, by_id) for site in sites} | {s.name for s in sites}


async def _provider_device_names(db: AsyncSession) -> set[str]:
    """Names live devices of an inventory provider hold: a bundle cannot add a local one."""
    return set(
        (
            await db.execute(
                select(Device.name).where(
                    Device.provider_id != LOCAL_INVENTORY, Device.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )


def _site_payload_keys(payload: dict[str, Any]) -> set[str]:
    """The path and the name a site a bundle adds will be found by."""
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        return set()
    parent = normalize_site_path(payload.get("parent"))
    return {name.strip(), f"{parent}/{name.strip()}" if parent else name.strip()}


def _planned_files(payload: dict[str, Any]) -> dict[tuple[str, str], str | None]:
    """The ``(repository, path)`` of each file a file repository entry catalogs, to its checksum."""
    repository = payload.get("name")
    files = payload.get("files")
    if not isinstance(repository, str) or not isinstance(files, list):
        return {}
    planned: dict[tuple[str, str], str | None] = {}
    # A key listed twice is one row on import, the last entry winning.
    last_by_key = {
        str(entry.get("object_key")): entry for entry in files if isinstance(entry, dict)
    }
    for entry in last_by_key.values():
        if not isinstance(entry.get("filename"), str):
            continue
        folder = entry.get("folder_path")
        folder = folder.strip("/") if isinstance(folder, str) else ""
        filename = entry["filename"]
        sha256 = entry.get("sha256")
        planned[(repository, f"{folder}/{filename}" if folder else filename)] = (
            sha256 if isinstance(sha256, str) else None
        )
    return planned


def _plan_backend(planned: dict[str, set[str]], payload: dict[str, Any]) -> None:
    """Record a backend a preview passed, under the selectors a secret may use.

    A new backend's scheme and name default to its tag on import
    (``SecretBackendAdapter.apply_upsert``), so they do here too.
    """
    tag = payload.get("tag")
    if not isinstance(tag, str) or not tag:
        return
    planned["backend_ref"].add(tag)
    planned["backend_scheme"].add(str(payload.get("scheme") or tag))
    planned["backend_name"].add(str(payload.get("name") or tag))


def _to_import_payloads(
    bundle: ImportBundle,
    *,
    force_schedule_disabled: bool = True,
) -> dict[PlatformSyncResourceFamily, list[dict[str, Any]]]:
    payloads: dict[PlatformSyncResourceFamily, list[dict[str, Any]]] = {
        family: [] for family in ADAPTER_REGISTRY
    }

    payloads[PlatformSyncResourceFamily.SECRET] = [
        _import_model_dump(item) for item in bundle.secrets
    ]
    payloads[PlatformSyncResourceFamily.SITE] = [_import_model_dump(item) for item in bundle.sites]
    payloads[PlatformSyncResourceFamily.DEVICE] = [
        _import_model_dump(item) for item in bundle.devices
    ]

    flow_payloads: list[dict[str, Any]] = []
    for item in bundle.flows:
        payload = _import_model_dump(item)
        definition = payload.get("definition")
        payload["definition"] = deserialize_flow_definition(
            definition if isinstance(definition, dict) else {},
            flow_defaults=bundle.flow_defaults,
        )
        payload["kind"] = "definition"
        flow_payloads.append(payload)

    for item in bundle.flow_attachments:
        payload = _import_model_dump(item)
        payload["kind"] = "attachment"
        flow_payloads.append(payload)

    payloads[PlatformSyncResourceFamily.FLOW] = flow_payloads

    payloads[PlatformSyncResourceFamily.VARIABLE] = [
        _import_model_dump(item) for item in bundle.variables
    ]
    payloads[PlatformSyncResourceFamily.NOTIFICATION_DESTINATION] = [
        _import_model_dump(item) for item in bundle.notification_destinations
    ]

    schedule_payloads: list[dict[str, Any]] = []
    for item in bundle.schedules:
        payload = _import_model_dump(item)
        payload["flow_name"] = payload.pop("flow", "")
        enabled = bool(payload.pop("enabled", True))
        # Imported schedules are disabled by default so a YAML import cannot
        # accidentally start automation before an operator reviews the result.
        payload["status"] = (
            "disabled" if force_schedule_disabled else "active" if enabled else "disabled"
        )
        if "params" in payload:
            payload["params_json"] = payload.pop("params")
        if "related_targets" in payload:
            payload["related_targets_json"] = payload.pop("related_targets")
        schedule_payloads.append(payload)
    payloads[PlatformSyncResourceFamily.SCHEDULE] = schedule_payloads

    webhook_payloads: list[dict[str, Any]] = []
    for item in bundle.webhooks:
        payload = _import_model_dump(item)
        payload["target_flow_name"] = payload.pop("flow", None)
        if "allowed_source_ips" in payload:
            payload["allowed_source_ips_json"] = payload.pop("allowed_source_ips")
        if "payload_mapping" in payload:
            payload["payload_mapping_json"] = payload.pop("payload_mapping")
        webhook_payloads.append(payload)
    payloads[PlatformSyncResourceFamily.WEBHOOK_ENDPOINT] = webhook_payloads

    payloads[PlatformSyncResourceFamily.GIT_REPOSITORY] = [
        _import_model_dump(item) for item in bundle.git_repositories
    ]
    payloads[PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG] = [
        _import_model_dump(item) for item in bundle.inventory_providers
    ]
    payloads[PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION] = [
        _import_model_dump(item) for item in bundle.flow_subscriptions
    ]

    payloads[PlatformSyncResourceFamily.SECRET_BACKEND] = [
        _import_model_dump(item) for item in bundle.secret_backends
    ]
    payloads[PlatformSyncResourceFamily.FILE_REPOSITORY] = [
        _import_model_dump(item) for item in bundle.file_repositories
    ]
    payloads[PlatformSyncResourceFamily.REGISTRY_CREDENTIAL] = [
        _import_model_dump(item) for item in bundle.registry_credentials
    ]
    payloads[PlatformSyncResourceFamily.PERMISSION_OVERRIDE] = [
        _import_model_dump(item) for item in bundle.permission_overrides
    ]
    payloads[PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE] = [
        _import_model_dump(item) for item in bundle.permission_action_overrides
    ]
    payloads[PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE] = [
        _import_model_dump(item) for item in bundle.permission_step_up_overrides
    ]
    payloads[PlatformSyncResourceFamily.PLATFORM_SETTING] = [
        _import_model_dump(item) for item in bundle.platform_settings
    ]
    payloads[PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE] = [
        _import_model_dump(item) for item in bundle.platform_sync_profiles
    ]

    # Families without single-YAML sections intentionally stay empty.
    return payloads


def render(items_by_family: dict[str, list[dict[str, Any]]]) -> bytes:
    """Render parsed single-YAML family payloads to YAML bytes.

    This helper is intentionally pure for layout-level reuse.
    """
    return yaml.dump(
        items_by_family,
        Dumper=_IndentedDumper,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    ).encode("utf-8")


def parse_bundle(content: bytes) -> Any:
    """Parse and validate single-YAML bytes into an ``ImportBundle`` model."""
    try:
        data = load_bounded(content, max_bytes=MAX_BUNDLE_BYTES)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML parse error: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Invalid YAML: root must be a mapping")

    bundle = ImportBundle.model_validate(data)

    if bundle.schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(
            "Unsupported schema version: "
            f"{bundle.schema_version} (supported: {sorted(SUPPORTED_SCHEMA_VERSIONS)})"
        )

    return bundle


def parse(
    content: bytes,
    *,
    force_schedule_disabled: bool = True,
) -> dict[PlatformSyncResourceFamily, list[dict[str, Any]]]:
    """Parse single-YAML bytes into adapter family payloads.

    Parsing stays schema-aware via ``ImportBundle`` validation so callers retain
    the existing validation/compat behavior.
    """
    bundle = parse_bundle(content)
    return _to_import_payloads(bundle, force_schedule_disabled=force_schedule_disabled)


def _export_data(export_bundle: ExportBundle) -> dict[str, Any]:
    """The plain data an export bundle is written as."""
    export_data = export_bundle.model_dump(mode="json", exclude_none=True)
    # A platform setting stored as unset keeps ``value: null``: the field is
    # required, and dropping it would leave an entry no import can read.
    for entry in export_data.get("platform_settings") or []:
        entry.setdefault("value", None)
    return export_data


def _as_read_back(value: Any) -> Any:
    """``value`` as parsing its YAML text gives it back.

    That is ``value`` itself for JSON data, but for one character: YAML counts
    U+0085 (next line) as a line break and reads it back as another one. A
    string that holds it takes the way through the text, so it still equals
    the same string in an exported bundle.
    """
    if isinstance(value, str):
        return yaml.safe_load(_dump_yaml(value)) if "\x85" in value else value
    if isinstance(value, dict):
        return {_as_read_back(key): _as_read_back(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_as_read_back(item) for item in value]
    return value


def _dump_yaml(data: Any) -> str:
    return yaml.dump(
        data,
        Dumper=_IndentedDumper,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    )


def dump_export_bundle(export_bundle: ExportBundle) -> str:
    """Serialize an export bundle to canonical single-layout YAML."""
    return _dump_yaml(_export_data(export_bundle))


async def _resolve_active_org_slug(db: AsyncSession) -> str | None:
    """Slug of the ambient org, or None when running unscoped."""
    active = current_org_id.get()
    if isinstance(active, Unscoped):
        return None
    return await db.scalar(select(Organization.slug).where(Organization.id == active))


async def _export_organizations(db: AsyncSession) -> list[OrganizationBundle]:
    """Serialize the platform's org directory: orgs, memberships, IdP mappings.

    All three tables are platform-global, so this is independent of the
    ambient org — every export carries the full directory.
    """
    orgs = (await db.execute(select(Organization).order_by(Organization.slug))).scalars().all()
    membership_rows = (
        await db.execute(
            select(OrgMembership, User.sub, User.username).join(
                User, User.id == OrgMembership.user_id
            )
        )
    ).all()
    mapping_rows = (await db.execute(select(OrgIdpMapping))).scalars().all()

    members_by_org: dict[Any, list[OrgMemberBundle]] = {}
    for membership, sub, username in membership_rows:
        # DB role/source columns are plain strings; write paths validate them
        # against the same closed sets the bundle models pin down.
        members_by_org.setdefault(membership.org_id, []).append(
            OrgMemberBundle.model_validate(
                {
                    "user": sub,
                    "username": username,
                    "role": membership.role,
                    "source": membership.source,
                }
            )
        )
    mappings_by_org: dict[Any, list[OrgIdpMappingBundle]] = {}
    for mapping in mapping_rows:
        mappings_by_org.setdefault(mapping.org_id, []).append(
            OrgIdpMappingBundle.model_validate(
                {
                    "claim": mapping.claim,
                    "value": mapping.value,
                    "role": mapping.role,
                    "is_active": mapping.is_active,
                }
            )
        )

    return [
        OrganizationBundle(
            slug=org.slug,
            name=org.name,
            description=org.description,
            is_active=org.is_active,
            is_shared=org.is_shared,
            members=sorted(members_by_org.get(org.id, []), key=lambda m: m.user),
            idp_mappings=sorted(mappings_by_org.get(org.id, []), key=lambda m: (m.claim, m.value)),
        )
        for org in orgs
    ]


def _org_change_route(
    org: Organization | None, org_bundle: OrganizationBundle
) -> tuple[str, str] | None:
    """The direct route of the import's write to an organization, or None if it makes none."""
    if org is None:
        return ("POST", "/orgs")
    if (org.name, org.description, org.is_active, org.is_shared) != (
        org_bundle.name,
        org_bundle.description,
        org_bundle.is_active,
        org_bundle.is_shared,
    ):
        return ("PATCH", f"/orgs/{org.slug}")
    return None


def _member_change_route(
    slug: str, membership: OrgMembership | None, member: OrgMemberBundle
) -> tuple[str, str] | None:
    """The direct route of the import's write to a membership, or None if it makes none."""
    if membership is None:
        return ("POST", f"/orgs/{slug}/members")
    if (membership.role, membership.source) != (member.role, member.source):
        return ("PATCH", f"/orgs/{slug}/members/{membership.user_id}")
    return None


def _idp_mapping_change_route(
    slug: str, existing: OrgIdpMapping | None, mapping: OrgIdpMappingBundle
) -> tuple[str, str] | None:
    """The direct route of the import's write to an IdP mapping, or None if it makes none."""
    if existing is None:
        return ("POST", f"/orgs/{slug}/idp-mappings")
    if (existing.role, existing.is_active) != (mapping.role, mapping.is_active):
        return ("PATCH", f"/orgs/{slug}/idp-mappings/{existing.id}")
    return None


async def _override_change_route(
    db: AsyncSession, family: PlatformSyncResourceFamily, item: Any
) -> tuple[str, str] | None:
    """The direct route of an override upsert, or None when it leaves the live row as it is.

    ``item`` is a bundle entry or its import payload of ``family``; both carry
    the override's key fields and ``policy``. The row is looked up the way the
    adapter's upsert looks it up.
    """
    if family == PlatformSyncResourceFamily.PERMISSION_OVERRIDE:
        live = await db.scalar(
            select(PermissionOverride.policy).where(
                PermissionOverride.method == item.method.strip().upper(),
                PermissionOverride.path == item.path.strip(),
            )
        )
    elif family == PlatformSyncResourceFamily.PLATFORM_SETTING:
        key = item.key.strip()
        stored = await db.scalar(
            select(PlatformSettingOverride).where(PlatformSettingOverride.key == key)
        )
        if stored is not None and stored.value == item.value:
            return None
        return ("PUT", f"/settings/platform-configuration/{key}")
    elif family == PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE:
        live_required = await db.scalar(
            select(PermissionStepUpOverride.required).where(
                PermissionStepUpOverride.action == item.action.strip()
            )
        )
        return None if live_required == item.required else _OVERRIDE_ROUTES[family]
    else:
        live = await db.scalar(
            select(PermissionActionOverride.policy).where(
                PermissionActionOverride.action == item.action.strip()
            )
        )
    return None if live == item.policy else _OVERRIDE_ROUTES[family]


async def _write_permitted(
    may_change_access: MayChangeAccess | None,
    route: tuple[str, str],
    result: ImportResult,
    entry: str,
) -> bool:
    """Whether the import may make an access write; one it may not is reported instead."""
    if may_change_access is None or await may_change_access(*route):
        return True
    result.warnings.append(f"{entry} left as it is: you do not have the rights to change it")
    return False


async def _apply_org_members(
    db: AsyncSession,
    org: Organization,
    members: list[OrgMemberBundle],
    result: ImportResult,
    may_change_access: MayChangeAccess | None = None,
) -> None:
    summary = result.organizations
    for member in members:
        user = await db.scalar(select(User).where(User.sub == member.user))
        if user is None:
            # Users come from the identity provider; an import never creates
            # them, so an unknown subject is a warning, not an error.
            summary.warnings.append(
                f"organization '{org.slug}': no user with subject '{member.user}' — "
                "membership skipped"
            )
            continue
        existing = await db.scalar(
            select(OrgMembership).where(
                OrgMembership.user_id == user.id, OrgMembership.org_id == org.id
            )
        )
        route = _member_change_route(org.slug, existing, member)
        if route is None or not await _write_permitted(
            may_change_access,
            route,
            result,
            f"organization '{org.slug}': membership for '{member.user}'",
        ):
            continue
        if existing is None:
            db.add(
                OrgMembership(
                    user_id=user.id,
                    org_id=org.id,
                    role=member.role,
                    source=member.source,
                )
            )
        else:
            existing.role = member.role
            existing.source = member.source
            existing.updated_at = datetime.now(UTC)
    await db.flush()


async def _apply_org_idp_mappings(
    db: AsyncSession,
    org: Organization,
    mappings: list[OrgIdpMappingBundle],
    result: ImportResult,
    may_change_access: MayChangeAccess | None = None,
) -> None:
    # Reconciliation only reads the configured group claim; a mapping for any
    # other claim would be stored but never grant membership. Skip it with a
    # warning instead of importing a silently dead rule — mirrors the guard the
    # create-mapping API enforces (routers/orgs.py).
    configured_claim = get_settings().org_idp_group_claim
    for mapping in mappings:
        if mapping.claim != configured_claim:
            result.organizations.warnings.append(
                f"organization '{org.slug}': IdP mapping for value "
                f"'{mapping.value}' skipped — claim '{mapping.claim}' is not the "
                f"configured group claim '{configured_claim}' "
                "(HEGEMONY_ORG_IDP_GROUP_CLAIM)"
            )
            continue
        existing = await db.scalar(
            select(OrgIdpMapping).where(
                OrgIdpMapping.org_id == org.id,
                OrgIdpMapping.claim == mapping.claim,
                OrgIdpMapping.value == mapping.value,
            )
        )
        route = _idp_mapping_change_route(org.slug, existing, mapping)
        if route is None or not await _write_permitted(
            may_change_access,
            route,
            result,
            f"organization '{org.slug}': IdP mapping for value '{mapping.value}'",
        ):
            continue
        if existing is None:
            db.add(
                OrgIdpMapping(
                    org_id=org.id,
                    claim=mapping.claim,
                    value=mapping.value,
                    role=mapping.role,
                    is_active=mapping.is_active,
                )
            )
        else:
            existing.role = mapping.role
            existing.is_active = mapping.is_active
            existing.updated_at = datetime.now(UTC)
    await db.flush()


async def _apply_organizations(
    db: AsyncSession,
    bundle_orgs: list[OrganizationBundle],
    result: ImportResult,
    may_change_access: MayChangeAccess | None = None,
) -> None:
    """Upsert the org directory (orgs, memberships, IdP mappings) by slug.

    ``is_shared`` is applied authoritatively: when a bundle entry carries the
    flag, any org currently designated shared loses it first, so the import
    converges to the bundle's designation regardless of the previous state
    (and the single-shared-org unique index stays satisfiable).

    With ``may_change_access``, each write is first put to it as its direct
    route; an entry it refuses is left as it is and reported.
    """
    summary = result.organizations
    shared_slugs = [b.slug for b in bundle_orgs if b.is_shared]
    if len(shared_slugs) > 1:
        summary.errors.append(
            f"organizations {shared_slugs}: at most one entry may set is_shared — "
            "directory section skipped"
        )
        return
    if shared_slugs:
        # Clear a differing current designation up front (bundle wins).
        current_shared = await db.scalar(
            select(Organization).where(
                Organization.is_shared.is_(True), Organization.slug != shared_slugs[0]
            )
        )
        if current_shared is not None:
            if not await _write_permitted(
                may_change_access,
                ("PATCH", f"/orgs/{current_shared.slug}"),
                result,
                f"organization directory (shared designation held by '{current_shared.slug}')",
            ):
                return  # the bundle's designation cannot be applied while it is held
            current_shared.is_shared = False
            current_shared.updated_at = datetime.now(UTC)
            await db.flush()

    for org_bundle in bundle_orgs:
        try:
            org = await db.scalar(select(Organization).where(Organization.slug == org_bundle.slug))
            route = _org_change_route(org, org_bundle)
            if route is None or not await _write_permitted(
                may_change_access, route, result, f"organization '{org_bundle.slug}'"
            ):
                summary.skipped += 1
            elif org is None:
                org = Organization(
                    slug=org_bundle.slug,
                    name=org_bundle.name,
                    description=org_bundle.description,
                    is_active=org_bundle.is_active,
                    is_shared=org_bundle.is_shared,
                )
                db.add(org)
                await db.flush()
                # Mirror interactive org creation: every org gets the shared
                # internal object store provisioned as its file repository.
                # Lazy import — the provisioning helper lives in the router
                # module and importing it at module load would be a cycle.
                from .....routers.repositories import provision_org_file_repository

                await provision_org_file_repository(db, org.id, org.slug)
                summary.created += 1
            else:
                org.name = org_bundle.name
                org.description = org_bundle.description
                org.is_active = org_bundle.is_active
                org.is_shared = org_bundle.is_shared
                org.updated_at = datetime.now(UTC)
                summary.updated += 1
            if org is None:
                continue  # not created, so nothing holds its members or mappings

            await _apply_org_members(db, org, org_bundle.members, result, may_change_access)
            await _apply_org_idp_mappings(
                db, org, org_bundle.idp_mappings, result, may_change_access
            )
        except Exception as exc:  # noqa: BLE001 — one org's failure must not sink the rest
            summary.errors.append(f"organization '{org_bundle.slug}': {exc}")


async def _org_directory_routes(
    db: AsyncSession, bundle_orgs: list[OrganizationBundle]
) -> set[tuple[str, str]]:
    """Direct routes for the directory changes ``_apply_organizations`` would make."""
    shared_slugs = [b.slug for b in bundle_orgs if b.is_shared]
    if len(shared_slugs) > 1:
        return set()  # the import skips the whole section
    changes: list[tuple[str, str] | None] = []
    if shared_slugs:
        current_shared = await db.scalar(
            select(Organization.slug).where(
                Organization.is_shared.is_(True), Organization.slug != shared_slugs[0]
            )
        )
        if current_shared is not None:
            changes.append(("PATCH", f"/orgs/{current_shared}"))

    configured_claim = get_settings().org_idp_group_claim
    for org_bundle in bundle_orgs:
        slug = org_bundle.slug
        org = await db.scalar(select(Organization).where(Organization.slug == slug))
        changes.append(_org_change_route(org, org_bundle))

        for member in org_bundle.members:
            user = await db.scalar(select(User).where(User.sub == member.user))
            if user is None:
                continue  # skipped with a warning
            membership = (
                None
                if org is None
                else await db.scalar(
                    select(OrgMembership).where(
                        OrgMembership.user_id == user.id, OrgMembership.org_id == org.id
                    )
                )
            )
            changes.append(_member_change_route(slug, membership, member))

        for mapping in org_bundle.idp_mappings:
            if mapping.claim != configured_claim:
                continue  # skipped with a warning
            existing = (
                None
                if org is None
                else await db.scalar(
                    select(OrgIdpMapping).where(
                        OrgIdpMapping.org_id == org.id,
                        OrgIdpMapping.claim == mapping.claim,
                        OrgIdpMapping.value == mapping.value,
                    )
                )
            )
            changes.append(_idp_mapping_change_route(slug, existing, mapping))
    return {route for route in changes if route is not None}


async def access_change_routes(db: AsyncSession, yaml_content: str) -> list[tuple[str, str]]:
    """The direct API routes that make the access changes this bundle would make.

    Covers the sections that decide who can do what: the organization
    directory (organizations, memberships, IdP mappings) and both permission
    override families. Each entry is compared with live state the way the
    import applies it, names trimmed as the import trims them, so an entry the
    import would leave unchanged or skip maps to no route. Returns
    ``(method, path)`` pairs with concrete paths, sorted. A bundle that does
    not parse, or holds a name the import refuses, maps to none: the import
    refuses it before applying anything.

    The import puts the same route to its ``may_change_access`` check again
    right before each write (see :func:`import_single_yaml`).
    """
    try:
        bundle = parse_bundle(yaml_content.encode("utf-8"))
    except (ValidationError, ValueError):
        return []
    normalized = ImportResult(success=True)
    _normalize_display_names(bundle, normalized)
    if not normalized.success:
        return []

    routes = await _org_directory_routes(db, list(bundle.organizations))
    for family, items in (
        (PlatformSyncResourceFamily.PERMISSION_OVERRIDE, bundle.permission_overrides),
        (PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE, bundle.permission_action_overrides),
        (
            PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE,
            bundle.permission_step_up_overrides,
        ),
        (PlatformSyncResourceFamily.PLATFORM_SETTING, bundle.platform_settings),
    ):
        for item in items:
            route = await _override_change_route(db, family, item)
            if route is not None:
                routes.add(route)
    return sorted(routes)


async def secret_backend_change_routes(
    db: AsyncSession, yaml_content: str
) -> list[tuple[str, str]]:
    """The direct API routes that make the secret-backend changes this bundle would make.

    A backend the bundle adds maps to ``POST /settings/secrets-backends``, one
    it changes to ``PATCH /settings/secrets-backends/{id}``; one it leaves as
    it is maps to none. Each entry is compared with live state the way the
    import compares it. Those routes ask for a fresh sign-in, so an import
    that makes the same change asks for one too. A bundle that does not
    parse maps to none: the import refuses it before applying anything.
    """
    try:
        bundle = parse_bundle(yaml_content.encode("utf-8"))
    except (ValidationError, ValueError):
        return []
    if not bundle.secret_backends:
        return []
    family = PlatformSyncResourceFamily.SECRET_BACKEND
    adapter = ADAPTER_REGISTRY.get(family)
    if adapter is None:
        return []
    live = (await _load_live_payload_maps(db, {family: None}, include_file_catalog=False)).get(
        family, {}
    )
    routes: set[tuple[str, str]] = set()
    for payload in _to_import_payloads(bundle).get(family, []):
        try:
            validated = adapter.validate(payload)
        except (ValidationError, ValueError):
            continue  # refused by the import itself
        natural_key, display_name = _natural_key_and_display_name(
            family, validated, _canonical_model_dump(validated)
        )
        change_kind, _diff = _diff_payloads(
            display_name=display_name,
            desired=_normalize_for_diff(validated, family=family),
            live=live.get(natural_key),
        )
        if change_kind == PlatformSyncChangeKind.NOOP:
            continue
        backend_id = await db.scalar(
            select(SecretBackend.id).where(SecretBackend.tag == natural_key)
        )
        if backend_id is None:
            routes.add(("POST", "/settings/secrets-backends"))
        else:
            routes.add(("PATCH", f"/settings/secrets-backends/{backend_id}"))
    return sorted(routes)


# The sections whose sizes the export log line carries.
_EXPORT_SUMMARY_SECTIONS = (
    "organizations",
    "sites",
    "devices",
    "flows",
    "variables",
    "flow_attachments",
    "notification_destinations",
    "schedules",
    "webhooks",
    "git_repositories",
    "flow_subscriptions",
    "inventory_providers",
    "secret_backends",
    "secrets",
    "file_repositories",
    "registry_credentials",
    "permission_overrides",
    "permission_action_overrides",
    "permission_step_up_overrides",
    "platform_settings",
    "platform_sync_profiles",
)


async def export_single_yaml(
    db: AsyncSession,
    *,
    skip_unlinked_webhooks: bool = False,
    include_file_catalog: bool = False,
) -> str:
    """Build and dump all non-deleted entities to the single-YAML layout.

    ``include_file_catalog`` adds each file repository's ``files`` and
    ``folders``: the metadata of what it stores, never the contents. An
    import on an instance that reaches the same objects claims them.

    ``skip_unlinked_webhooks`` leaves out a webhook endpoint with no linked
    flow instead of refusing the export. It is for callers that keep only the
    objects of chosen flows (see :func:`export_bundle_data`), never for an
    export meant to be complete.

    Data extraction is delegated entirely to the platform-sync adapters
    (the same code path used by the exploded layout). Adapter payloads
    are validated directly against public ``*Bundle`` models, with a few
    inline conversions for schedule/webhook/attachment shapes that differ
    from the adapter export payloads.
    """
    export_bundle = await _build_export_bundle(
        db,
        skip_unlinked_webhooks=skip_unlinked_webhooks,
        include_file_catalog=include_file_catalog,
    )
    yaml_content = dump_export_bundle(export_bundle)

    _EXPORT_LOGGER.info(
        "export_yaml summary",
        extra={
            "action": "export_yaml",
            "schema_version": CURRENT_SCHEMA_VERSION,
            "organization": export_bundle.organization,
            **{
                section: len(getattr(export_bundle, section) or [])
                for section in _EXPORT_SUMMARY_SECTIONS
            },
        },
    )

    return yaml_content


async def export_bundle_data(
    db: AsyncSession,
    families: Set[PlatformSyncResourceFamily],
    *,
    skip_unlinked_webhooks: bool = False,
) -> dict[str, Any]:
    """What parsing :func:`export_single_yaml` gives, for the sections of ``families`` only."""
    export_bundle = await _build_export_bundle(
        db, scope=dict.fromkeys(families), skip_unlinked_webhooks=skip_unlinked_webhooks
    )
    return _as_read_back(_export_data(export_bundle))


async def _build_export_bundle(
    db: AsyncSession,
    *,
    scope: _LiveScope | None = None,
    skip_unlinked_webhooks: bool = False,
    include_file_catalog: bool = False,
) -> ExportBundle:
    """Gather the export bundle: all of it, or the families and names in ``scope``.

    See :func:`export_single_yaml` for the flags. A scoped bundle leaves the
    organization directory out: no resource family is compared with it.
    """
    from packages.core.defaults import DEFAULT_DEVICE_MGMT_PORT, DEFAULT_DEVICE_PLATFORM
    from packages.core.enums import PlatformSyncResourceFamily as _Family

    from ..adapters import get_adapter
    from ..adapters.flow import FlowAttachmentPayload

    async def _items(family: _Family) -> list:
        if scope is None:
            return await get_adapter(family).export_items(db)
        if family not in scope:
            return []
        names = scope[family]
        if names is None:
            return await get_adapter(family).export_items(db)
        return await get_adapter(family).export_named_items(db, names)

    def _opt_dict(value: Any) -> dict[str, Any] | None:
        return value if isinstance(value, dict) and value else None

    def _opt_list(value: Any) -> list[Any] | None:
        return value if isinstance(value, list) and value else None

    def _normalize_notification_destination(payload: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(payload)
        cleaned["config_json"] = cleaned.get("config_json") or {}
        return cleaned

    def _site_bundle(payload: dict[str, Any]):
        site_payload = {
            "name": payload["name"],
            "description": payload.get("description"),
            "location": payload.get("location"),
            "tags": _opt_dict(payload.get("tags")),
            "parent": payload.get("parent"),
        }
        return get_adapter(_Family.SITE).payload_model().model_validate(site_payload)

    def _device_bundle(payload: dict[str, Any]):
        device_payload = {
            "attributes": payload.get("attributes", {}),
            "mgmt_ips": payload.get("mgmt_ips", []),
            "name": payload["name"],
            "hostname": payload.get("hostname"),
            "mgmt_host": payload["mgmt_host"],
            "mgmt_port": payload.get("mgmt_port", DEFAULT_DEVICE_MGMT_PORT),
            "site": payload.get("site"),
            "access_config": _opt_dict(payload.get("access_config")),
            "platform": payload.get("platform", DEFAULT_DEVICE_PLATFORM),
            "tags": _opt_dict(payload.get("tags")),
        }
        return get_adapter(_Family.DEVICE).payload_model().model_validate(device_payload)

    def _schedule_bundle(payload: dict[str, Any]):
        schedule_payload = {
            "name": payload["name"],
            "flow": payload.get("flow_name") or "",
            "schedule_type": payload.get("schedule_type", "recurring"),
            "run_at": payload.get("run_at"),
            "cron_expression": payload.get("cron_expression"),
            "interval_seconds": payload.get("interval_seconds"),
            "timezone": payload.get("timezone", "UTC"),
            "related_targets": _opt_dict(payload.get("related_targets_json")),
            "params": _opt_dict(payload.get("params_json")),
            "enabled": payload.get("status") == "active",
        }
        return ScheduleBundle.model_validate(schedule_payload)

    def _flow_subscription_bundle(payload: dict[str, Any]):
        subscription_payload = {
            "flow": payload["flow"],
            "destination": payload["destination"],
            "event": payload["event"],
            "enabled": bool(payload.get("enabled", True)),
            "filters_json": _opt_dict(payload.get("filters_json")),
        }
        return FlowNotificationSubscriptionBundle.model_validate(subscription_payload)

    def _webhook_bundle(payload: dict[str, Any]):
        flow = payload.get("target_flow_name")
        if not flow:
            # A webhook endpoint always targets a flow, but the FK is
            # ON DELETE SET NULL, so a purged flow can leave one unlinked. The
            # bundle has no way to say "endpoint with no flow", and silently
            # skipping it would make the export quietly lossy.
            raise ExportBlockedError(
                f"Webhook endpoint '{payload.get('name')}' has no linked flow, so it "
                "cannot be exported. Re-point it at a flow or delete it, then export "
                "again.",
                detail={"family": "webhook", "name": payload.get("name")},
            )
        webhook_payload = {
            "name": payload["name"],
            "description": payload.get("description"),
            "flow": flow,
            # The adapter resolves secret_id to the secret's name; only the
            # name travels, never the value the backend holds.
            "secret_ref": payload.get("secret_ref"),
            "auth_mode": payload.get("auth_mode", "hmac_sha256"),
            "replay_window_seconds": payload.get("replay_window_seconds", 300),
            "rate_limit_per_minute": payload.get("rate_limit_per_minute", 60),
            "flow_version": payload.get("flow_version"),
            "allowed_source_ips": _opt_list(payload.get("allowed_source_ips_json")),
            "payload_mapping": _opt_dict(payload.get("payload_mapping_json")),
            "enabled": bool(payload.get("enabled", True)),
        }
        return WebhookEndpointBundle.model_validate(webhook_payload)

    organization_slug = await _resolve_active_org_slug(db)
    organization_bundles = await _export_organizations(db) if scope is None else []

    site_items = await _items(_Family.SITE)
    device_items = await _items(_Family.DEVICE)
    flow_items = await _items(_Family.FLOW)
    variable_items = await _items(_Family.VARIABLE)
    destination_items = await _items(_Family.NOTIFICATION_DESTINATION)
    schedule_items = await _items(_Family.SCHEDULE)
    webhook_items = await _items(_Family.WEBHOOK_ENDPOINT)
    git_repo_items = await _items(_Family.GIT_REPOSITORY)
    inventory_provider_items = await _items(_Family.INVENTORY_PROVIDER_CONFIG)
    subscription_items = await _items(_Family.FLOW_NOTIFICATION_SUBSCRIPTION)
    secret_backend_items = await _items(_Family.SECRET_BACKEND)
    secret_items = await _items(_Family.SECRET)
    file_repository_items = await _items(_Family.FILE_REPOSITORY)
    registry_credential_items = await _items(_Family.REGISTRY_CREDENTIAL)
    permission_override_items = await _items(_Family.PERMISSION_OVERRIDE)
    permission_action_override_items = await _items(_Family.PERMISSION_ACTION_OVERRIDE)
    permission_step_up_override_items = await _items(_Family.PERMISSION_STEP_UP_OVERRIDE)
    platform_setting_items = await _items(_Family.PLATFORM_SETTING)
    platform_sync_profile_items = await _items(_Family.PLATFORM_SYNC_PROFILE)

    # Split flow definitions and attachments (FlowAdapter mixes both)
    flow_definition_payloads = [
        item.payload for item in flow_items if item.payload.get("kind") != "attachment"
    ]
    flow_attachment_payloads = [
        item.payload for item in flow_items if item.payload.get("kind") == "attachment"
    ]

    site_bundles = [_site_bundle(item.payload) for item in site_items]
    device_bundles = [_device_bundle(item.payload) for item in device_items]
    variable_bundles: list[VariableBundle] = [
        VariableBundle.model_validate(get_adapter(_Family.VARIABLE).validate(item.payload))
        for item in variable_items
    ]
    destination_bundles: list[NotificationDestinationBundle] = [
        NotificationDestinationBundle.model_validate(
            get_adapter(_Family.NOTIFICATION_DESTINATION).validate(
                _normalize_notification_destination(item.payload)
            )
        )
        for item in destination_items
    ]
    schedule_bundles = [_schedule_bundle(item.payload) for item in schedule_items]
    webhook_bundles = [
        _webhook_bundle(item.payload)
        for item in webhook_items
        if not (skip_unlinked_webhooks and not item.payload.get("target_flow_name"))
    ]
    git_repo_bundles: list[GitRepositoryBundle] = [
        GitRepositoryBundle.model_validate(
            get_adapter(_Family.GIT_REPOSITORY).validate(item.payload)
        )
        for item in git_repo_items
    ]
    inventory_provider_bundles: list[InventoryProviderConfigBundle] = [
        InventoryProviderConfigBundle.model_validate(
            get_adapter(_Family.INVENTORY_PROVIDER_CONFIG).validate(item.payload)
        )
        for item in inventory_provider_items
    ]
    secret_backend_bundles: list[SecretBackendBundle] = [
        SecretBackendBundle.model_validate(item.payload) for item in secret_backend_items
    ]
    # Where each secret lives and which keys it holds; the values never leave
    # the backend.
    secret_bundles: list[SecretBundle] = [
        SecretBundle(
            name=item.payload["name"],
            description=item.payload.get("description"),
            backend_ref=item.payload.get("backend_ref"),
            folder=item.payload.get("folder"),
            claimed=bool(item.payload.get("claimed", False)),
            keys=_opt_list(item.payload.get("keys")),
        )
        for item in secret_items
    ]
    file_catalog = (
        await FileRepositoryAdapter().export_catalog(db)
        if include_file_catalog and file_repository_items
        else {}
    )
    file_repository_bundles: list[FileRepositoryBundle] = [
        FileRepositoryBundle.model_validate(
            {
                **item.payload,
                "files": file_catalog.get(item.natural_key, {}).get("files") or None,
                "folders": file_catalog.get(item.natural_key, {}).get("folders") or None,
            }
        )
        for item in file_repository_items
    ]
    registry_credential_bundles: list[RegistryCredentialBundle] = [
        RegistryCredentialBundle.model_validate(item.payload) for item in registry_credential_items
    ]
    permission_override_bundles: list[PermissionOverrideBundle] = [
        PermissionOverrideBundle.model_validate(item.payload) for item in permission_override_items
    ]
    permission_action_override_bundles: list[PermissionActionOverrideBundle] = [
        PermissionActionOverrideBundle.model_validate(item.payload)
        for item in permission_action_override_items
    ]
    platform_setting_bundles: list[PlatformSettingBundle] = [
        PlatformSettingBundle.model_validate(item.payload) for item in platform_setting_items
    ]
    permission_step_up_override_bundles: list[PermissionStepUpOverrideBundle] = [
        PermissionStepUpOverrideBundle.model_validate(item.payload)
        for item in permission_step_up_override_items
    ]
    platform_sync_profile_bundles: list[PlatformSyncProfileBundle] = [
        PlatformSyncProfileBundle.model_validate(item.payload)
        for item in platform_sync_profile_items
    ]

    flow_adapter = get_adapter(_Family.FLOW)
    flow_bundles = []
    attachment_bundles = []
    for payload in flow_definition_payloads:
        model = flow_adapter.validate(payload)
        flow_bundles.append(model)
    for payload in flow_attachment_payloads:
        model = flow_adapter.validate(payload)
        if isinstance(model, FlowAttachmentPayload):
            attachment_bundles.append(
                FlowAttachmentBundle(
                    flow=model.flow,
                    filename=model.filename,
                    content=model.content,
                    git_repository=model.git_repository,
                    git_file_path=model.git_file_path,
                )
            )

    subscription_bundles = sorted(
        [_flow_subscription_bundle(item.payload) for item in subscription_items],
        key=lambda b: (b.flow, b.destination, str(b.event)),
    )

    return ExportBundle(
        schema_version=CURRENT_SCHEMA_VERSION,
        exported_at=datetime.now(UTC),
        organization=organization_slug,
        organizations=organization_bundles,
        sites=site_bundles,
        devices=device_bundles,
        flows=flow_bundles,
        variables=variable_bundles,
        flow_attachments=attachment_bundles,
        notification_destinations=destination_bundles,
        schedules=schedule_bundles,
        webhooks=webhook_bundles,
        git_repositories=git_repo_bundles,
        flow_subscriptions=subscription_bundles,
        inventory_providers=inventory_provider_bundles,
        secret_backends=secret_backend_bundles,
        secrets=secret_bundles,
        file_repositories=file_repository_bundles,
        registry_credentials=registry_credential_bundles,
        permission_overrides=permission_override_bundles,
        permission_action_overrides=permission_action_override_bundles,
        permission_step_up_overrides=permission_step_up_override_bundles,
        platform_settings=platform_setting_bundles,
        platform_sync_profiles=platform_sync_profile_bundles,
        flow_defaults=FLOW_DEFAULTS,
    )


async def import_single_yaml(
    request: ImportRequest,
    db: AsyncSession,
    *,
    created_by: str | None = None,
    post_commit_actions: list[Any] | None = None,
    force_schedule_disabled: bool = True,
    pending_default_targets: PendingDefaultTargets | None = None,
    allow_host_access: bool = False,
    may_change_access: MayChangeAccess | None = None,
    catalog_platform_admin: bool | None = None,
) -> ImportResult:
    """Import entities from the single-YAML layout (v1/v2 schema).

    ``catalog_platform_admin``: the caller is a platform admin, so a file
    repository's catalog may name any object in its bucket; otherwise a
    platform-bucket repository's catalog stays in the organization's own
    namespace. ``None`` takes ``allow_host_access`` (an import the platform
    runs itself passes True for both).

    A flow whose device-target defaults name devices that do not exist is still
    imported, without those names, and each such field becomes a warning. When
    ``pending_default_targets`` is given, every flow definition applied records
    its unresolved fields there (or clears its entry), so a caller that brings
    inventory in afterwards can resolve them again.

    ``allow_host_access``: an admin requested the import, so a flow may add or
    change container host-access options. Otherwise a flow may only keep the
    ones its steps already hold; one that would add or change any is an error
    of that flow, in a dry run as in a real import.

    ``may_change_access``: when given, every write to an organization,
    membership, IdP mapping or permission override is first put to it as the
    direct route ``(method, path)`` that makes it, against the live row as it
    is at that moment. A write it refuses is not made: the entry is left as it
    is and named in ``warnings``, in a dry run as in a real import. ``None``
    (a platform admin, or an import the platform runs itself) writes them all.
    """
    result = ImportResult(success=True, dry_run=request.dry_run)

    try:
        bundle = parse_bundle(request.yaml_content.encode("utf-8"))
        # Before the bundle is flattened into payloads: normalization has to
        # reach the values the apply actually reads, and _to_import_payloads
        # copies them out.
        _normalize_display_names(bundle, result)
        if not result.success:
            return result
        # Flattening hydrates each flow, which moves settings under the
        # deprecated ``config`` key into ``params``: read which steps had
        # them first, so a dry run and an import both say so.
        for flow in bundle.flows:
            result.warnings.extend(
                legacy_step_config_warnings(flow.definition, flow_name=flow.name)
            )
        family_payloads = _to_import_payloads(
            bundle, force_schedule_disabled=force_schedule_disabled
        )
    except ValidationError as exc:
        result.success = False
        for error in exc.errors():
            _route_validation_error(result, error)
        return result
    except ValueError as exc:
        result.success = False
        result.warnings.append(str(exc))
        return result

    target_org_slug: str | None = bundle.organization
    bundle_orgs: list[OrganizationBundle] = list(bundle.organizations)

    savepoint = await db.begin_nested()
    org_token = None

    try:
        # The org directory applies first so a bundle can create the very org
        # its resource sections target.
        if bundle_orgs:
            await _apply_organizations(db, bundle_orgs, result, may_change_access)

        if target_org_slug is not None:
            target_org = await db.scalar(
                select(Organization).where(Organization.slug == target_org_slug)
            )
            if target_org is None:
                await savepoint.rollback()
                result.success = False
                result.warnings.append(
                    f"Target organization '{target_org_slug}' does not exist and is "
                    "not defined in the bundle's organizations section."
                )
                return result
            # Bind the tenancy net to the bundle's org: every resource apply
            # (and the live-state diff below) is confined to it, instead of
            # landing in whatever org the caller's request happened to resolve.
            org_token = current_org_id.set(target_org.id)

        result.organization = target_org_slug or await _resolve_active_org_slug(db)

        # The live catalog is read only when the bundle carries one to compare.
        live_payload_maps = await _load_live_payload_maps(
            db,
            _live_scope(family_payloads),
            include_file_catalog=any(
                repo.files or repo.folders for repo in bundle.file_repositories or []
            ),
        )
        # Backends this preview would create or change, filled in as each one
        # passes its checks below (backends apply before secrets): a secret may
        # name one before it exists.
        # Local devices and repository files the bundle adds, which a preview
        # does not create either: a flow may name them before they exist.
        planned_devices: set[str] = set()
        planned_files: dict[tuple[str, str], str | None] = {}
        # Site paths and names the import will find when it gets to devices:
        # live ones (read once) and the ones this bundle adds.
        planned_sites: set[str] = set()
        live_sites: set[str] | None = None
        provider_owned: set[str] = set()
        planned_backends: dict[str, set[str]] = {
            "backend_ref": set(),
            "backend_scheme": set(),
            "backend_name": set(),
        }

        for family in _SINGLE_YAML_APPLY_ORDER:
            adapter = ADAPTER_REGISTRY.get(family)
            if adapter is None:
                continue

            payload_items = family_payloads.get(family, [])
            if not payload_items:
                continue

            live_payloads = live_payload_maps.get(family, {})
            flow_names_in_import: set[str] = set()
            # Flows a preview would change, for the publication check below.
            flow_names_previewed: set[str] = set()

            for payload in payload_items:
                summary = None
                try:
                    # Egress admission before validate/diff, so the comparison
                    # below sees the clamped shape (a widened step in the
                    # bundle would otherwise re-diff as a change on every
                    # import) and the operator sees each dropped rule as a
                    # warning instead of a silent narrowing.
                    if (
                        family == PlatformSyncResourceFamily.FLOW
                        and isinstance(payload.get("definition"), dict)
                        and payload.get("kind") != "attachment"
                    ):
                        clamped_definition, egress_clamped = clamp_container_egress_for_import(
                            payload["definition"]
                        )
                        if egress_clamped:
                            payload = {**payload, "definition": clamped_definition}
                            display = str(payload.get("name") or "unknown")
                            for report in egress_clamped:
                                result.warnings.append(
                                    f"Flow '{display}': egress clamped on import — {report}"
                                )
                    reject_env_file_refs(family, payload)
                    validated = adapter.validate(payload)
                    summary_name = _summary_attr_for_family(family, model=validated)
                    if summary_name is None:
                        continue
                    summary = getattr(result, summary_name)

                    payload_dump = _canonical_model_dump(validated)
                    natural_key, display_name = _natural_key_and_display_name(
                        family, validated, payload_dump
                    )
                    live_payload = live_payloads.get(natural_key)
                    desired_payload = _normalize_for_diff(validated, family=family)
                    if family == PlatformSyncResourceFamily.FILE_REPOSITORY:
                        live_payload = _scope_catalog_to_desired(desired_payload, live_payload)
                    change_kind, diff = _diff_payloads(
                        display_name=display_name,
                        desired=desired_payload,
                        live=live_payload,
                    )
                    # Host-access options are admin-only when a flow is saved.
                    # The adapter refuses to add or change one at apply; this
                    # makes a preview, which applies nothing, say the same.
                    if (
                        family == PlatformSyncResourceFamily.FLOW
                        and not allow_host_access
                        and change_kind != PlatformSyncChangeKind.NOOP
                        and not isinstance(validated, FlowAttachmentPayload)
                    ):
                        live_definition = (live_payload or {}).get("definition")
                        refuse_host_access_additions_for_import(
                            payload_dump.get("definition") or {},
                            live_definition if isinstance(live_definition, dict) else None,
                        )
                    if (
                        family == PlatformSyncResourceFamily.FLOW
                        and not allow_host_access
                        and change_kind != PlatformSyncChangeKind.NOOP
                        and isinstance(validated, FlowAttachmentPayload)
                    ):
                        # The adapter refuses this at apply too; the flow's
                        # definition is checked as stored and as imported.
                        flow_definitions = [
                            (live_payloads.get(validated.flow) or {}).get("definition"),
                            *(
                                item.get("definition")
                                for item in payload_items
                                if item.get("kind") != "attachment"
                                and item.get("name") == validated.flow
                            ),
                        ]
                        for flow_definition in flow_definitions:
                            if isinstance(flow_definition, dict):
                                refuse_host_access_attachment_changes_for_import(
                                    flow_definition, [validated.filename]
                                )

                    # Checks apply_upsert also makes, run here so a preview
                    # reports the item errors the import would.
                    if change_kind != PlatformSyncChangeKind.NOOP:
                        adapter.check_payload(payload_dump)
                    # The diff leaves the backend out, so an unchanged secret
                    # still needs its backend checked: that it exists here,
                    # and that it is the one the secret already lives in.
                    # Otherwise a preview calls it skipped and the import then
                    # fails on it.
                    # Provider names are unique whatever the type: a preview
                    # reports a taken name as the import will.
                    if isinstance(adapter, InventoryProviderConfigAdapter) and (
                        change_kind != PlatformSyncChangeKind.NOOP
                    ):
                        await adapter.check_name_available(db, payload_dump)
                    if isinstance(adapter, SecretAdapter):
                        await adapter.check_import_backend(
                            db,
                            natural_key,
                            payload_dump,
                            planned_backends if request.dry_run else None,
                        )

                    has_imported_secret_values = (
                        family == PlatformSyncResourceFamily.SECRET
                        and isinstance(payload_dump.get("values"), dict)
                    )
                    if change_kind == PlatformSyncChangeKind.NOOP:
                        if has_imported_secret_values and not request.dry_run:
                            item_savepoint = await db.begin_nested()
                            try:
                                deferred_actions = await adapter.apply_upsert(
                                    db, natural_key, payload_dump
                                )
                            except Exception:
                                await item_savepoint.rollback()
                                raise
                            else:
                                await item_savepoint.commit()

                            if post_commit_actions is not None and deferred_actions:
                                post_commit_actions.extend(deferred_actions)
                        summary.skipped += 1
                        continue

                    if may_change_access is not None and family in _OVERRIDE_ROUTES:
                        # Decided on the live row as it is now, not on the
                        # state the diff above was computed from.
                        route = await _override_change_route(db, family, validated)
                        if route is None or not await _write_permitted(
                            may_change_access,
                            route,
                            result,
                            f"{family.value.replace('_', ' ')} '{display_name}'",
                        ):
                            summary.skipped += 1
                            continue

                    if request.dry_run:
                        if family == PlatformSyncResourceFamily.SECRET_BACKEND:
                            _plan_backend(planned_backends, payload_dump)
                        if family == PlatformSyncResourceFamily.DEVICE:
                            if live_sites is None:
                                live_sites = await _site_keys(db)
                                provider_owned = await _provider_device_names(db)
                            # Only a device the import would accept (see
                            # DeviceAdapter.apply_upsert): one whose site it
                            # finds, under a name no provider's device has.
                            device_name = str(payload_dump.get("name") or "")
                            site = normalize_site_path(payload_dump.get("site"))
                            if device_name not in provider_owned and (
                                not site or site in live_sites or site in planned_sites
                            ):
                                planned_devices.add(device_name)
                        if family == PlatformSyncResourceFamily.SITE:
                            planned_sites.update(_site_payload_keys(payload_dump))
                        if family == PlatformSyncResourceFamily.FILE_REPOSITORY:
                            planned_files.update(_planned_files(payload_dump))
                        if family == PlatformSyncResourceFamily.SCHEDULE:
                            result.warnings.extend(
                                await unresolved_schedule_targets(
                                    db,
                                    display_name,
                                    payload_dump.get("related_targets_json"),
                                    planned_devices=planned_devices,
                                )
                            )
                        if family == PlatformSyncResourceFamily.FLOW:
                            previewed = _flow_name_from_validated_model(validated)
                            if previewed is not None:
                                flow_names_previewed.add(previewed)
                            if previewed is not None and not isinstance(
                                validated, FlowAttachmentPayload
                            ):
                                # The device and file references the import
                                # would not find, reported before it runs.
                                result.warnings.extend(
                                    await unresolved_flow_references(
                                        db,
                                        previewed,
                                        payload_dump.get("definition") or {},
                                        planned_devices=planned_devices,
                                        planned_files=planned_files,
                                    )
                                )
                        if change_kind == PlatformSyncChangeKind.CREATE:
                            summary.created += 1
                        elif change_kind == PlatformSyncChangeKind.UPDATE:
                            summary.updated += 1
                        if diff is not None:
                            summary.diffs.append(diff)
                        if family == PlatformSyncResourceFamily.WEBHOOK_ENDPOINT:
                            warning = _webhook_import_warning(
                                display_name,
                                payload_dump,
                                created=change_kind == PlatformSyncChangeKind.CREATE,
                            )
                            if warning is not None:
                                result.warnings.append(warning)
                        continue

                    item_savepoint = await db.begin_nested()
                    unresolved_targets: list[UnresolvedDefaultTargets] = []
                    # Published once the item is written, not if it fails.
                    item_warnings: list[str] = []
                    try:
                        if isinstance(adapter, FlowAdapter):
                            deferred_actions = await adapter.apply_upsert(
                                db,
                                natural_key,
                                payload_dump,
                                unresolved_default_targets=unresolved_targets,
                                reference_warnings=item_warnings,
                                allow_host_access=allow_host_access,
                            )
                        elif isinstance(adapter, ScheduleAdapter):
                            deferred_actions = await adapter.apply_upsert(
                                db,
                                natural_key,
                                payload_dump,
                                reference_warnings=item_warnings,
                            )
                        elif isinstance(adapter, FileRepositoryAdapter):
                            deferred_actions = await adapter.apply_upsert(
                                db,
                                natural_key,
                                payload_dump,
                                platform_admin=(
                                    allow_host_access
                                    if catalog_platform_admin is None
                                    else catalog_platform_admin
                                ),
                                reference_warnings=item_warnings,
                            )
                        else:
                            deferred_actions = await adapter.apply_upsert(
                                db, natural_key, payload_dump
                            )
                    except Exception:
                        await item_savepoint.rollback()
                        raise
                    else:
                        await item_savepoint.commit()
                    result.warnings.extend(item_warnings)

                    if post_commit_actions is not None and deferred_actions:
                        post_commit_actions.extend(deferred_actions)
                    if family == PlatformSyncResourceFamily.FLOW:
                        flow_name = _flow_name_from_validated_model(validated)
                        if flow_name is not None:
                            flow_names_in_import.add(flow_name)
                        if flow_name is not None and not isinstance(
                            validated, FlowAttachmentPayload
                        ):
                            result.warnings.extend(
                                gap.describe(flow_name) for gap in unresolved_targets
                            )
                            if pending_default_targets is not None:
                                pending_key = (current_org_id.get(), flow_name)
                                if unresolved_targets:
                                    pending_default_targets[pending_key] = unresolved_targets
                                else:
                                    pending_default_targets.pop(pending_key, None)

                    if change_kind == PlatformSyncChangeKind.CREATE:
                        summary.created += 1
                    else:
                        summary.updated += 1
                    if diff is not None:
                        summary.diffs.append(diff)
                    if family == PlatformSyncResourceFamily.WEBHOOK_ENDPOINT:
                        warning = _webhook_import_warning(
                            display_name,
                            payload_dump,
                            created=change_kind == PlatformSyncChangeKind.CREATE,
                        )
                        if warning is not None:
                            result.warnings.append(warning)
                except Exception as exc:
                    if summary is None:
                        if (
                            family == PlatformSyncResourceFamily.FLOW
                            and isinstance(payload, dict)
                            and payload.get("kind") == "attachment"
                        ):
                            summary_name = "flow_attachments"
                        else:
                            summary_name = _summary_attr_for_family(family, model=payload)
                        if summary_name is None:
                            continue
                        summary = getattr(result, summary_name)
                    item_name = str(payload.get("name") or payload.get("filename") or "<unknown>")
                    summary.errors.append(f"{family.value} '{item_name}': {exc}")

            if family == PlatformSyncResourceFamily.FLOW and not request.dry_run:
                await _commit_imported_flow_drafts(
                    db,
                    flow_names=flow_names_in_import,
                    created_by=created_by,
                    allow_host_access=allow_host_access,
                    warnings=result.warnings,
                )
            elif family == PlatformSyncResourceFamily.FLOW and not allow_host_access:
                # A preview applies nothing, so it reports the drafts as they
                # stand: the ones the import would commit and could not.
                for flow_name in sorted(flow_names_previewed):
                    live_flow = await _latest_live_flow(db, flow_name)
                    if live_flow is None:
                        continue
                    steps = await host_access_attachment_publication_steps(db, live_flow)
                    if steps:
                        result.warnings.append(_unpublished_draft_warning(flow_name, steps))

        if request.dry_run:
            await savepoint.rollback()
        else:
            await savepoint.commit()
    except Exception as exc:
        await savepoint.rollback()
        result.success = False
        result.warnings.append(f"Database transaction failed: {exc}")
        return result
    finally:
        if org_token is not None:
            current_org_id.reset(org_token)

    # Every per-section summary, so a new section's errors fail the import too.
    all_sections = [value for _name, value in result if isinstance(value, ImportSummary)]
    if any(s.errors for s in all_sections):
        result.success = False
        if any(s.created + s.updated > 0 for s in all_sections):
            result.warnings.insert(
                0,
                "Partial import: some entities were imported successfully while others failed;"
                " see section errors for details.",
            )

    _IMPORT_LOGGER.info(
        "import_yaml summary",
        extra={
            "action": "import_yaml",
            "dry_run": request.dry_run,
            "success": result.success,
            "organization": result.organization,
            "organizations_created": result.organizations.created,
            "organizations_updated": result.organizations.updated,
            "secrets_created": result.secrets.created,
            "secrets_updated": result.secrets.updated,
            "sites_created": result.sites.created,
            "sites_updated": result.sites.updated,
            "devices_created": result.devices.created,
            "devices_updated": result.devices.updated,
            "flows_created": result.flows.created,
            "flows_updated": result.flows.updated,
            "variables_created": result.variables.created,
            "variables_updated": result.variables.updated,
            "flow_attachments_created": result.flow_attachments.created,
            "flow_attachments_updated": result.flow_attachments.updated,
            "notification_destinations_created": result.notification_destinations.created,
            "notification_destinations_updated": result.notification_destinations.updated,
            "schedules_created": result.schedules.created,
            "schedules_updated": result.schedules.updated,
            "webhooks_created": result.webhooks.created,
            "webhooks_updated": result.webhooks.updated,
            "git_repositories_created": result.git_repositories.created,
            "git_repositories_updated": result.git_repositories.updated,
            "flow_subscriptions_created": result.flow_subscriptions.created,
            "flow_subscriptions_updated": result.flow_subscriptions.updated,
            "inventory_providers_created": result.inventory_providers.created,
            "inventory_providers_updated": result.inventory_providers.updated,
            "secret_backends_created": result.secret_backends.created,
            "secret_backends_updated": result.secret_backends.updated,
            "file_repositories_created": result.file_repositories.created,
            "file_repositories_updated": result.file_repositories.updated,
            "registry_credentials_created": result.registry_credentials.created,
            "registry_credentials_updated": result.registry_credentials.updated,
            "permission_overrides_created": result.permission_overrides.created,
            "permission_overrides_updated": result.permission_overrides.updated,
            "permission_action_overrides_created": result.permission_action_overrides.created,
            "permission_action_overrides_updated": result.permission_action_overrides.updated,
            "permission_step_up_overrides_created": result.permission_step_up_overrides.created,
            "permission_step_up_overrides_updated": result.permission_step_up_overrides.updated,
            "platform_settings_created": result.platform_settings.created,
            "platform_settings_updated": result.platform_settings.updated,
        },
    )

    return result


__all__ = [
    "access_change_routes",
    "dump_export_bundle",
    "export_bundle_data",
    "export_single_yaml",
    "import_single_yaml",
    "parse",
    "parse_bundle",
    "render",
]
