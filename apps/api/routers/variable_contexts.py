# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Variable Contexts API — insertion candidates for the UI VariablePicker."""

import asyncio
import json
import logging
import re
from collections import deque
from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core.flow_definition import normalize_form_key
from packages.core.step_handlers.registry import get_handler_type
from packages.core.tenancy import is_default_org

from ..auth import CurrentOrg
from ..db import get_db
from ..models import FlowDefinition, FlowDefinitionVersion, Secret, Variable
from ..schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from ..services.file_refs import FILE_VALUE_FIELDS, REPOSITORY_FILE_FIELD_TYPE
from ..services.flow_outputs import get_flow_output_definitions
from ..services.secret_clients import get_backend_client_for
from ..tenancy import OrgContext
from ..tenancy_orm import org_read_filter
from .secrets import discover_unmanaged_backend_secrets

logger = logging.getLogger(__name__)

router = APIRouter(tags=["variable-contexts"])

_RUN_FLOW_HANDLER = "flow.run"


# ============================================================
# Response Schemas
# ============================================================


class VariableEntry(BaseModel):
    """A single insertable variable/template reference."""

    name: str = Field(..., description="Display name")
    insert_text: str = Field(..., description="Text to insert at cursor")
    description: str | None = Field(None, description="Short description")
    type: str | None = Field(None, description="Value type hint (e.g. string, bool, object)")
    preview: str | None = Field(None, description="Truncated current value preview")


class VariableGroup(BaseModel):
    """A sub-group of variable entries within a scope (e.g. one node in step outputs)."""

    group_id: str = Field(..., description="Sub-group identifier")
    label: str = Field(..., description="Human-readable sub-group label")
    entries: list[VariableEntry] = Field(default_factory=list)


class VariableScope(BaseModel):
    """A group of related variable entries."""

    scope: str = Field(..., description="Scope identifier")
    label: str = Field(..., description="Human-readable group label")
    variables: list[VariableEntry] = Field(default_factory=list)
    groups: list[VariableGroup] | None = Field(
        None, description="Optional sub-groups (e.g. per-node step outputs)"
    )


class VariableContextResponse(BaseModel):
    """All available variable scopes for the picker."""

    scopes: list[VariableScope]


# ============================================================
# Static scope builders
# ============================================================

_STEP_OUTPUT_FIELDS = [
    ("summary", "Step summary text", "string"),
    ("metrics", "Step metrics object", "object"),
    ("success", "Whether step succeeded (bool)", "bool"),
    ("status", "Step status string", "string"),
    ("error", "Error message (null if success)", "string"),
    ("evidence_count", "Number of evidence artifacts", "int"),
    ("finished_at", "Step completion timestamp", "string"),
    ("output", "Handler output (e.g. output.stdout, output.stderr)", "object"),
]

# What a decision node records as its output once a person picks an option.
_DECISION_OUTPUT_FIELDS: tuple[Mapping[str, str], ...] = (
    {"name": "option", "description": "ID of the option picked", "type": "string"},
    {"name": "label", "description": "Label of the option picked", "type": "string"},
    {"name": "actor", "description": "Who picked the option", "type": "string"},
    {"name": "comment", "description": "Comment given with the choice", "type": "string"},
)


def _build_run_metadata_scope() -> VariableScope:
    return VariableScope(
        scope="run_metadata",
        label="Run Metadata",
        variables=[
            VariableEntry(
                name="run_id",
                insert_text="{{ run_id }}",
                description="Current run ID",
                type="string",
            ),
            VariableEntry(
                name="flow_name",
                insert_text="{{ flow_name }}",
                description="Flow name",
                type="string",
            ),
            VariableEntry(
                name="run_name",
                insert_text="{{ run_name }}",
                description="Run name",
                type="string",
            ),
        ],
    )


def _build_control_flow_scope(definition_json: dict[str, Any] | None) -> VariableScope:
    """Run-scoped variables (set by set_vars nodes) and loop iteration context.

    Variable names are discovered from the flow's set_vars nodes; loop.* entries
    are only meaningful inside a loop body.
    """
    variables: list[VariableEntry] = []
    seen: set[str] = set()
    graph = (definition_json or {}).get("graph", {}) if isinstance(definition_json, dict) else {}
    nodes = graph.get("nodes", []) if isinstance(graph, dict) else []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = node.get("type")
        if node_type == "set_vars":
            for assignment in node.get("assignments") or []:
                name = assignment.get("name") if isinstance(assignment, dict) else None
                if isinstance(name, str) and name and name not in seen:
                    seen.add(name)
                    variables.append(
                        VariableEntry(
                            name=f"run.vars.{name}",
                            insert_text=f"{{{{ run.vars.{name} }}}}",
                            description="Run-scoped variable (set by a Set Variables node)",
                            type="any",
                        )
                    )
        elif node_type == "loop":
            loop_id = node.get("id")
            if isinstance(loop_id, str) and loop_id:
                variables.append(
                    VariableEntry(
                        name=f"loops.{loop_id}.item",
                        insert_text=f"{{{{ loops.{loop_id}.item }}}}",
                        description="Named loop's current item; only inside that loop's body",
                        type="any",
                    )
                )
    variables.extend(
        [
            VariableEntry(
                name="loop.index",
                insert_text="{{ loop.index }}",
                description="Current loop iteration index (0-based); only inside a loop body",
                type="number",
            ),
            VariableEntry(
                name="loop.item",
                insert_text="{{ loop.item }}",
                description="Current for-each item; only inside a for_each loop body",
                type="any",
            ),
        ]
    )
    return VariableScope(scope="control_flow", label="Loop & Run Variables", variables=variables)


def _build_step_metadata_scope() -> VariableScope:
    return VariableScope(
        scope="step_metadata",
        label="Step Metadata",
        variables=[
            VariableEntry(
                name="step_id",
                insert_text="{{ step_id }}",
                description="Current step node ID",
                type="string",
            ),
            VariableEntry(
                name="tags",
                insert_text="{{ tags.KEY }}",
                description=(
                    "The step's own tags as a key=value map, e.g. {{ tags.env }} - "
                    "only on steps that carry at least one tag"
                ),
                type="object",
            ),
            VariableEntry(
                name="tags.phase",
                insert_text="{{ tags.phase }}",
                description=(
                    "The step's conventional phase tag (e.g. PREPARE, IMPLEMENTATION) - "
                    "only on steps that carry that tag"
                ),
                type="string",
            ),
            VariableEntry(
                name="tags.kind",
                insert_text="{{ tags.kind }}",
                description=(
                    "The step's conventional kind tag (e.g. CHECK, ACTION) - "
                    "only on steps that carry that tag"
                ),
                type="string",
            ),
        ],
    )


def _build_device_context_scope() -> VariableScope:
    return VariableScope(
        scope="device_context",
        label="Device Context",
        variables=[
            VariableEntry(
                name="device.hostname",
                insert_text="{{ device.hostname }}",
                description="Target device hostname",
            ),
            VariableEntry(
                name="device.mgmt_host",
                insert_text="{{ device.mgmt_host }}",
                description="Target device management address",
            ),
            VariableEntry(
                name="device.platform",
                insert_text="{{ device.platform }}",
                description="Target device platform",
            ),
            VariableEntry(
                name="device.site.path",
                insert_text="{{ device.site.path }}",
                description="Target device site path from the root, e.g. emea/nl/ams01",
            ),
        ],
    )


# ============================================================
# Dynamic scope builders
# ============================================================


async def _build_global_variables_scope(db: AsyncSession, org: OrgContext) -> VariableScope:
    # Read-widened: shared-org variables resolve for every org at runtime
    # (the worker merges shared → own, own winning on name collisions), so
    # the picker must offer them too — with the same precedence.
    result = await db.execute(
        select(Variable.name, Variable.description, Variable.value, Variable.org_id).where(
            org_read_filter(Variable, org),
            Variable.deleted_at.is_(None),
        )
    )
    rows = result.all()
    own_names = {row.name for row in rows if row.org_id == org.org_id}
    entries = []
    for row in rows:
        from_shared = row.org_id != org.org_id
        if from_shared and row.name in own_names:
            # The org's own variable overrides the shared one at resolution
            # time; listing both would advertise a value that never applies.
            continue
        preview = None
        if row.value is not None:
            raw = str(row.value)
            preview = (raw[:77] + "...") if len(raw) > 80 else raw
        description = row.description
        if from_shared:
            description = (
                f"{description} — shared organization"
                if description
                else "Shared organization variable"
            )
        entries.append(
            VariableEntry(
                name=row.name,
                insert_text=f"{{{{ vars['{row.name}'] }}}}",
                description=description,
                type="string",
                preview=preview,
            )
        )
    return VariableScope(scope="global_variables", label="Global Variables", variables=entries)


_SECRETS_SCOPE_READ_TIMEOUT_S = 3.0
_SECRETS_SCOPE_READ_CONCURRENCY = 8


async def _build_secrets_scope(db: AsyncSession, org: OrgContext) -> VariableScope:
    """Build the Secrets scope, expanding each secret into its real keys.

    For each secret with an enabled, configured backend, key names are read
    from the backend (best-effort, concurrent, time-bounded) and exposed as
    ready-to-insert ``{{ secret('scheme://folder/key') }}`` entries grouped
    per secret. Secrets whose keys cannot be enumerated (no backend, read
    failure, timeout, or empty result) are omitted from the picker; users
    can still pick any sibling key and edit the resulting string by hand.
    """
    # Read-widened: the worker's secret() confinement admits the shared
    # org's namespace alongside the caller's own, so shared secrets are
    # resolvable from any org and belong in the picker.
    result = await db.execute(
        select(Secret).options(selectinload(Secret.backend)).where(org_read_filter(Secret, org))
    )
    secrets = list(result.scalars().all())

    semaphore = asyncio.Semaphore(_SECRETS_SCOPE_READ_CONCURRENCY)

    async def _read_keys(secret: Secret) -> list[str]:
        backend = secret.backend
        if backend is None or not backend.enabled:
            return []
        # All per-secret failure modes (misconfigured backend, slow read,
        # exception) are isolated to this coroutine so that one bad secret
        # never drops the whole picker. Previously the batch-level
        # `wait_for(gather(...))` gave every secret a single shared budget
        # and `get_backend_client(backend)` was outside the local try, so a
        # single misconfigured backend or a hung read could fail the request.
        try:
            backend_client = await get_backend_client_for(db, backend)
            if backend_client is None:
                return []
            async with semaphore:
                data = await asyncio.wait_for(
                    asyncio.to_thread(backend_client.read, secret.folder),
                    timeout=_SECRETS_SCOPE_READ_TIMEOUT_S,
                )
        except Exception as e:  # noqa: BLE001 - best-effort, never break picker
            logger.warning(
                "Failed to enumerate variable-context keys",
                extra={
                    "item_id": str(secret.id),
                    "backend_id": str(backend.id),
                    "error_type": type(e).__name__,
                },
            )
            return []
        if not data:
            return []
        return list(data.keys())

    keys_per_secret = await asyncio.gather(*[_read_keys(s) for s in secrets])

    groups: list[VariableGroup] = []
    for secret, keys in zip(secrets, keys_per_secret, strict=True):
        backend = secret.backend
        scheme = ((backend.scheme or "") if backend else "").strip()
        if not scheme:
            logger.warning(
                "Skipping variable-context entry because backend scheme is unavailable",
                extra={
                    "item_id": str(secret.id),
                    "backend_id": str(backend.id) if backend else None,
                },
            )
            continue
        folder = secret.folder or ""
        entries: list[VariableEntry] = []
        for key in keys:
            entries.append(
                VariableEntry(
                    name=key,
                    insert_text=f"{{{{ secret('{scheme}://{folder}/{key}') }}}}",
                    description=secret.description or f"Key in {scheme}://{folder}",
                    type="string",
                )
            )
        # Skip secrets we couldn't enumerate — an empty group is just noise in
        # the picker (and was previously filled with a generic <custom key>
        # placeholder that confused search).
        if not entries:
            continue
        label = secret.name
        if secret.org_id != org.org_id:
            label = f"{label} (shared)"
        groups.append(VariableGroup(group_id=str(secret.id), label=label, entries=entries))

    groups.extend(await _build_unmanaged_secret_groups(db, semaphore, org))

    return VariableScope(scope="secrets", label="Secrets", groups=groups)


async def _build_unmanaged_secret_groups(
    db: AsyncSession, semaphore: asyncio.Semaphore, org: OrgContext
) -> list[VariableGroup]:
    """Picker groups for secrets that exist in backends but not in Hegemony.

    Discovered by walking listable backends (best-effort, never breaks the picker);
    each item's keys are enumerated the same way as for registered secrets. Scoped
    to ``org`` so the picker never surfaces another tenant's secret paths, nor,
    outside the default organization, the paths outside ``orgs/``.
    """
    try:
        # Discovery walks external backends; give it the same interactive budget as the
        # per-secret reads so a stalled backend degrades to "no unmanaged groups" instead
        # of hanging the whole picker request.
        discovered = await asyncio.wait_for(
            discover_unmanaged_backend_secrets(
                db, org_slug=org.org_slug, org_is_default=is_default_org(org.org_id)
            ),
            timeout=_SECRETS_SCOPE_READ_TIMEOUT_S,
        )
    except Exception as e:  # noqa: BLE001 - best-effort, never break picker
        logger.warning(
            "Failed to discover unmanaged backend secrets",
            extra={"error_type": type(e).__name__},
        )
        return []

    async def _read_keys(backend: Any, folder: str) -> list[str]:
        try:
            backend_client = await get_backend_client_for(db, backend)
            if backend_client is None:
                return []
            async with semaphore:
                data = await asyncio.wait_for(
                    asyncio.to_thread(backend_client.read, folder),
                    timeout=_SECRETS_SCOPE_READ_TIMEOUT_S,
                )
        except Exception as e:  # noqa: BLE001 - best-effort, never break picker
            logger.warning(
                "Failed to enumerate keys of unmanaged backend secret",
                extra={
                    "backend_id": str(backend.id),
                    "folder": folder,
                    "error_type": type(e).__name__,
                },
            )
            return []
        return list(data.keys()) if data else []

    keys_per_item = await asyncio.gather(
        *[_read_keys(backend, folder) for backend, folder in discovered]
    )

    groups: list[VariableGroup] = []
    for (backend, folder), keys in zip(discovered, keys_per_item, strict=True):
        scheme = (backend.scheme or "").strip()
        if not scheme or not keys:
            continue
        entries = [
            VariableEntry(
                name=key,
                insert_text=f"{{{{ secret('{scheme}://{folder}/{key}') }}}}",
                description=f"Key in {scheme}://{folder} (not managed by Hegemony)",
                type="string",
            )
            for key in keys
        ]
        groups.append(
            VariableGroup(
                group_id=f"unmanaged:{backend.id}:{folder}",
                label=f"{folder.rsplit('/', 1)[-1]} ({backend.tag})",
                entries=entries,
            )
        )
    return groups


def _compile_interface_contract(definition_json: dict[str, Any]) -> dict[str, Any] | None:
    """Compile the form interface contract from the flow definition on demand.

    Returns None when the flow has no interface graph or the graph fails to
    parse/compile.
    """
    from packages.core.enums import InterfaceProblemSeverity

    from ..schemas import InterfaceGraph
    from ..services.flow_interface import compile_interface_graph, get_registry

    graph_data = definition_json.get("form")
    if not isinstance(graph_data, dict) or not graph_data.get("nodes"):
        return None
    try:
        graph = InterfaceGraph.model_validate(graph_data)
    except Exception:
        logger.warning("Invalid interface graph in flow definition", exc_info=True)
        return None
    contract, problems = compile_interface_graph(graph, get_registry())
    if any(p.severity == InterfaceProblemSeverity.ERROR for p in problems):
        return None
    return contract.model_dump(mode="json")


def _merge_definition_override(
    persisted_definition: dict[str, Any] | None,
    override_definition: dict[str, Any],
) -> dict[str, Any]:
    """Merge a persisted definition with an in-memory override.

    The override is authoritative for flow form state. Other persisted top-level
    keys (for example ``graph`` when only ``form`` changed) remain
    available so flow-specific scopes keep their non-edited context.
    """

    merged_definition = dict(persisted_definition or {})
    merged_definition.update(override_definition)

    merged_definition.pop("inputs", None)

    return merged_definition


def _file_field_entries(field_id: str, defn: dict[str, Any]) -> list[VariableEntry]:
    """The keys of a repository-file field's value, one entry each.

    A field taking several files holds a list: its entries read the first
    file (``[0]``); a loop over the list reads the same keys of each item.
    """
    config = defn.get("config")
    multiple = bool(defn.get("multiple") or (isinstance(config, dict) and config.get("multiple")))
    index = "[0]" if multiple else ""
    prefix = "First file: " if multiple else ""
    return [
        VariableEntry(
            name=f"{field_id}{index}.{key}",
            insert_text=f"{{{{ inputs['{field_id}']{index}.{key} }}}}",
            description=f"{prefix}{description}",
            type=value_type,
        )
        for key, description, value_type in FILE_VALUE_FIELDS
    ]


def _build_flow_inputs_scope(
    definition_json: dict[str, Any],
    compiled_contract: dict[str, Any] | None = None,
) -> VariableScope:
    entries: list[VariableEntry] = []
    seen: set[str] = set()

    # Form Interface Builder fields are the primary source of flow inputs. They
    # are exposed at runtime as ``{{ inputs['field_id'] }}`` just like legacy
    # inputs, so surface them in the picker.
    if compiled_contract:
        fields = compiled_contract.get("fields", {})
        if isinstance(fields, dict):
            for field_id, defn in fields.items():
                if isinstance(defn, dict) and defn.get("routes_to") == "related_targets":
                    continue
                if field_id in seen:
                    continue
                seen.add(field_id)
                desc = (
                    defn.get("description") or defn.get("label") if isinstance(defn, dict) else None
                )
                ftype = defn.get("type") if isinstance(defn, dict) else None
                entries.append(
                    VariableEntry(
                        name=field_id,
                        insert_text=f"{{{{ inputs['{field_id}'] }}}}",
                        description=desc,
                        type=ftype,
                    )
                )
                if ftype == REPOSITORY_FILE_FIELD_TYPE:
                    entries.extend(_file_field_entries(field_id, defn))

    return VariableScope(scope="flow_inputs", label="Flow Inputs", variables=entries)


def _build_targets_scope(compiled_contract: dict[str, Any] | None) -> VariableScope:
    """Target roles bound at run creation: ``{{ targets.<role> }}``.

    Roles come from interface fields routed to ``related_targets`` (the role
    defaults to the field id) — the same names the worker exposes as device
    lists in the control-flow template context.
    """
    entries: list[VariableEntry] = []
    seen: set[str] = set()
    if compiled_contract:
        fields = compiled_contract.get("fields", {})
        if isinstance(fields, dict):
            for field_id, defn in fields.items():
                if not isinstance(defn, dict) or defn.get("routes_to") != "related_targets":
                    continue
                role = (defn.get("role") or field_id).strip()
                if not role or role in seen:
                    continue
                seen.add(role)
                entries.append(
                    VariableEntry(
                        name=f"targets.{role}",
                        insert_text=f"{{{{ targets['{role}'] }}}}",
                        description="Device objects bound to this target role at run start "
                        "(each has name, mgmt_host, platform, …)",
                        type="list",
                    )
                )
    return VariableScope(scope="targets", label="Target Devices", variables=entries)


def _declared_output_fields(handler_id: object) -> tuple[Mapping[str, str], ...] | None:
    """The output keys the step type ``handler_id`` declares.

    None when the step type is not installed here (its keys are unknown);
    an installed step type that outputs nothing declares an empty tuple.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return None
    info = get_handler_type(handler_id)
    return info.output_fields if info is not None else None


def _build_step_outputs_scope(
    definition_json: dict[str, Any],
    *,
    predecessor_ids: set[str] | None = None,
    nested_outputs_by_node: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> VariableScope:
    graph = definition_json.get("graph", {})
    nodes = graph.get("nodes", [])
    groups: list[VariableGroup] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = node.get("type", "")
        if node_type not in ("step", "approval", "decision"):
            continue
        node_id = node.get("id", "")
        if not node_id:
            continue
        # If predecessor_ids is set, only include nodes that are predecessors
        if predecessor_ids is not None and node_id not in predecessor_ids:
            continue
        node_name = node.get("name", node_id)
        entries: list[VariableEntry] = []
        for field_name, field_desc, field_type in _STEP_OUTPUT_FIELDS:
            entries.append(
                VariableEntry(
                    name=f"{node_id}.{field_name}",
                    insert_text=f"{{{{ steps['{node_id}'].{field_name} }}}}",
                    description=field_desc,
                    type=field_type,
                )
            )
        declared = (
            _DECISION_OUTPUT_FIELDS
            if node_type == "decision"
            else _declared_output_fields(node.get("handler"))
        )
        for output_field in declared or ():
            name = output_field["name"]
            # Brackets, not dots: a key named like a dict method (items,
            # keys, get) would read the method.
            path = "".join(f"['{segment}']" for segment in name.split("."))
            entries.append(
                VariableEntry(
                    name=f"{node_id}.output.{name}",
                    insert_text=f"{{{{ steps['{node_id}'].output{path} }}}}",
                    description=output_field.get("description") or None,
                    type=output_field.get("type") or None,
                )
            )
        if declared is None:
            # A step type not installed here: its keys are unknown, so offer
            # the streams most steps report. An installed one lists its own
            # keys, or none when it outputs nothing.
            for sub_field, sub_desc in (
                ("output.stdout", "Standard output from handler"),
                ("output.stderr", "Standard error from handler"),
            ):
                entries.append(
                    VariableEntry(
                        name=f"{node_id}.{sub_field}",
                        insert_text=f"{{{{ steps['{node_id}'].{sub_field} }}}}",
                        description=sub_desc,
                    )
                )
        for output_id, output_def in (nested_outputs_by_node or {}).get(node_id, {}).items():
            label = output_def.get("label") if isinstance(output_def, dict) else None
            description = output_def.get("description") if isinstance(output_def, dict) else None
            output_type = output_def.get("type") if isinstance(output_def, dict) else None
            entries.append(
                VariableEntry(
                    name=f"{node_id}.outputs.{output_id}",
                    insert_text=f"{{{{ steps['{node_id}'].output.outputs['{output_id}'] }}}}",
                    description=description or label or "Child flow output",
                    type=output_type,
                )
            )
        groups.append(VariableGroup(group_id=node_id, label=node_name, entries=entries))
    return VariableScope(scope="step_outputs", label="Step Outputs", groups=groups)


def _build_notification_event_fields_scope(*, include_approval: bool = False) -> VariableScope:
    """Variables available inside a notification message template (title/body).

    This scope lists the per-event context fields (run + optional approval).
    Notification/approval template picker contexts also expose ``secret()`` /
    ``vars`` through sibling scopes; destination-message
    placeholder contexts do not.

    ``include_approval`` adds the ``approval.*`` fields. They are only meaningful
    for an approval node's own templates: run-event subscriptions and the in-flow
    notification handler never carry an approval context, so those contexts omit
    them.
    """
    variables = [
        VariableEntry(
            name="event",
            insert_text="{{ event }}",
            description="Notification event (e.g., run.completed)",
        ),
        VariableEntry(
            name="event_display",
            insert_text="{{ event_display }}",
            description="Human-readable event name",
        ),
        VariableEntry(
            name="ui_base_url",
            insert_text="{{ ui_base_url }}",
            description="Base URL for links back to the UI",
        ),
        VariableEntry(name="run.name", insert_text="{{ run.name }}", description="Run name"),
        VariableEntry(
            name="run.flow_name",
            insert_text="{{ run.flow_name }}",
            description="Flow name",
        ),
        VariableEntry(name="run.id", insert_text="{{ run.id }}", description="Run ID"),
        VariableEntry(name="run.status", insert_text="{{ run.status }}", description="Run status"),
        VariableEntry(
            name="run.flow_version",
            insert_text="{{ run.flow_version }}",
            description="Flow version number",
        ),
        VariableEntry(
            name="run.started_at",
            insert_text="{{ run.started_at }}",
            description="Run start timestamp (ISO 8601, may be empty)",
        ),
        VariableEntry(
            name="run.finished_at",
            insert_text="{{ run.finished_at }}",
            description="Run finish timestamp (ISO 8601, may be empty)",
        ),
        VariableEntry(
            name="run.error_message",
            insert_text="{{ run.error_message }}",
            description="Run error message (set on failure)",
        ),
        VariableEntry(
            name="run.failed_at_step_id",
            insert_text="{{ run.failed_at_step_id }}",
            description="Step ID where the run failed",
        ),
    ]

    if include_approval:
        variables += [
            VariableEntry(
                name="approval.id",
                insert_text="{{ approval.id }}",
                description="Approval request ID",
            ),
            VariableEntry(
                name="approval.title",
                insert_text="{{ approval.title }}",
                description="Approval title",
            ),
            VariableEntry(
                name="approval.message",
                insert_text="{{ approval.message }}",
                description="Approval message",
            ),
            VariableEntry(
                name="approval.status",
                insert_text="{{ approval.status }}",
                description="Approval status",
            ),
            VariableEntry(
                name="approval.decided_by",
                insert_text="{{ approval.decided_by }}",
                description="Approval decision actor",
            ),
            VariableEntry(
                name="approval.decision_comment",
                insert_text="{{ approval.decision_comment }}",
                description="Approval decision comment",
            ),
        ]

    variables.append(
        VariableEntry(
            name="target_lines",
            insert_text="{% for line in target_lines %}{{ line }}\n{% endfor %}",
            description="Per-role target device lines (list; iterate with a for loop)",
            type="list",
        )
    )

    return VariableScope(
        scope="notification_event_fields",
        label="Notification Event Fields",
        variables=variables,
    )


def _build_destination_message_fields_scope() -> VariableScope:
    """Variables usable in a destination's message fields.

    Destinations splice in the already-rendered ``{{ title }}`` and ``{{ body }}``
    (email subject/body, shoutrrr title/message, outgoing-webhook payload) via
    simple replacement; no other template expressions are resolved there.
    """
    return VariableScope(
        scope="destination_message_fields",
        label="Destination Message Fields",
        variables=[
            VariableEntry(
                name="title",
                insert_text="{{ title }}",
                description="Rendered notification title",
            ),
            VariableEntry(
                name="body",
                insert_text="{{ body }}",
                description="Rendered notification body",
            ),
        ],
    )


# ============================================================
# Graph helpers
# ============================================================


_JINJA_REF_RE = re.compile(r"\{\{(.+?)\}\}")


def _build_used_in_flow_scope(definition_json: dict[str, Any]) -> VariableScope:
    """Scan all node params/config in the flow graph and list unique template references.

    This gives the user a quick overview of which variables are already being
    used in the current flow.
    """
    refs: set[str] = set()
    graph = definition_json.get("graph", {})
    for node in graph.get("nodes", []):
        if not isinstance(node, dict):
            continue
        _scan_for_refs(node.get("params", {}), refs)
        _scan_for_refs(node.get("config", {}), refs)
    # Also scan flow-level settings
    _scan_for_refs(definition_json.get("settings", {}), refs)

    entries = [
        VariableEntry(
            name=ref.strip(),
            insert_text=f"{{{{ {ref.strip()} }}}}",
            description="Referenced in this flow",
        )
        for ref in sorted(refs)
    ]
    return VariableScope(scope="used_in_flow", label="Used in This Flow", variables=entries)


def _scan_for_refs(obj: Any, refs: set[str]) -> None:
    """Recursively scan a dict/list for Jinja {{ expr }} references."""
    if isinstance(obj, str):
        for m in _JINJA_REF_RE.finditer(obj):
            refs.add(m.group(1).strip())
    elif isinstance(obj, dict):
        for v in obj.values():
            _scan_for_refs(v, refs)
    elif isinstance(obj, list):
        for item in obj:
            _scan_for_refs(item, refs)


def _get_predecessor_ids(definition_json: dict[str, Any], target_node_id: str) -> set[str]:
    """Return node IDs of all topological predecessors of *target_node_id*.

    Walks backward through the graph edges so the returned set includes
    every node that could have executed *before* the target.
    """
    graph = definition_json.get("graph", {})
    edges = graph.get("edges", [])

    # Build reverse adjacency: target -> set of sources
    reverse_adj: dict[str, set[str]] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        src = edge.get("source")
        tgt = edge.get("target")
        if src and tgt:
            reverse_adj.setdefault(tgt, set()).add(src)

    # BFS backward from target_node_id
    visited: set[str] = set()
    queue = deque(reverse_adj.get(target_node_id, set()))
    while queue:
        nid = queue.popleft()
        if nid in visited:
            continue
        visited.add(nid)
        for parent in reverse_adj.get(nid, set()):
            if parent not in visited:
                queue.append(parent)

    return visited


def _run_flow_node_settings(node: Any) -> dict[str, Any] | None:
    """Merged config+params of a ``flow.run`` node, or None when it is not one."""
    if not isinstance(node, dict) or node.get("handler") != _RUN_FLOW_HANDLER:
        return None
    config = node.get("config") if isinstance(node.get("config"), dict) else {}
    params = node.get("params") if isinstance(node.get("params"), dict) else {}
    return {**config, **params}


def _child_flow_name(settings: dict[str, Any]) -> str:
    raw = settings.get("flow_name")
    return raw.strip() if isinstance(raw, str) else ""


def _child_flow_id(settings: dict[str, Any], flow_ids_by_name: dict[str, UUID]) -> UUID | None:
    """Resolve a ``flow.run`` node's child flow, by id or by name.

    Name references are the portable form used by imported bundles; they resolve
    at launch time, so the picker and the variable scopes resolve them the same
    way here.
    """
    raw_flow_id = settings.get("flow_id")
    if isinstance(raw_flow_id, str) and raw_flow_id.strip():
        try:
            return UUID(raw_flow_id.strip())
        except ValueError:
            return None
    name = _child_flow_name(settings)
    return flow_ids_by_name.get(name) if name else None


async def _resolve_child_flow_names(
    db: AsyncSession,
    definition_json: dict[str, Any],
    *,
    predecessor_ids: set[str] | None,
) -> dict[str, UUID]:
    """Map ``flow_name`` references in run_flow nodes to flow ids.

    Mirrors the launch-time lookup in the internal run-create endpoint: newest
    matching flow wins. Visibility is left to the tenancy net on
    ``FlowDefinition`` so a flow the caller may not read can never leak here.
    """
    names: set[str] = set()
    for node in definition_json.get("graph", {}).get("nodes", []):
        settings = _run_flow_node_settings(node)
        if settings is None:
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            continue
        if predecessor_ids is not None and node_id not in predecessor_ids:
            continue
        raw_flow_id = settings.get("flow_id")
        if isinstance(raw_flow_id, str) and raw_flow_id.strip():
            continue
        name = _child_flow_name(settings)
        if name:
            names.add(name)
    if not names:
        return {}

    rows = (
        await db.execute(
            select(FlowDefinition.id, FlowDefinition.name)
            .where(
                FlowDefinition.name.in_(names),
                FlowDefinition.deleted_at.is_(None),
            )
            .order_by(
                FlowDefinition.name,
                FlowDefinition.version.desc(),
                FlowDefinition.created_at.desc(),
            )
        )
    ).all()
    resolved: dict[str, UUID] = {}
    for child_flow_id, name in rows:
        resolved.setdefault(name, child_flow_id)
    return resolved


async def _load_nested_flow_outputs_by_node(
    db: AsyncSession,
    definition_json: dict[str, Any],
    *,
    predecessor_ids: set[str] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load child output definitions for configured predecessor run_flow nodes."""
    graph = definition_json.get("graph", {})
    nodes = graph.get("nodes", [])
    outputs_by_node: dict[str, dict[str, dict[str, Any]]] = {}
    requested_versions_by_node: dict[str, tuple[UUID, int]] = {}
    latest_version_flow_ids: set[UUID] = set()
    requested_pairs: set[tuple[UUID, int]] = set()
    flow_ids_by_name = await _resolve_child_flow_names(
        db,
        definition_json,
        predecessor_ids=predecessor_ids,
    )

    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            continue
        if predecessor_ids is not None and node_id not in predecessor_ids:
            continue
        settings = _run_flow_node_settings(node)
        if settings is None:
            continue
        if settings.get("wait_for_completion") is False:
            continue

        raw_version = settings.get("version")
        if raw_version is not None and (
            isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1
        ):
            continue

        child_flow_id = _child_flow_id(settings, flow_ids_by_name)
        if child_flow_id is None:
            continue

        if raw_version is None:
            latest_version_flow_ids.add(child_flow_id)
            continue

        pair = (child_flow_id, raw_version)
        requested_versions_by_node[node_id] = pair
        requested_pairs.add(pair)

    if latest_version_flow_ids:
        latest_rows = (
            await db.execute(
                select(FlowDefinition.id, FlowDefinition.committed_version).where(
                    FlowDefinition.id.in_(latest_version_flow_ids),
                    FlowDefinition.deleted_at.is_(None),
                )
            )
        ).all()
        latest_versions = {
            flow_id: committed_version
            for flow_id, committed_version in latest_rows
            if committed_version is not None
        }

        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_id = node.get("id")
            if not isinstance(node_id, str) or not node_id:
                continue
            if predecessor_ids is not None and node_id not in predecessor_ids:
                continue
            settings = _run_flow_node_settings(node)
            if settings is None:
                continue
            if settings.get("wait_for_completion") is False or settings.get("version") is not None:
                continue

            child_flow_id = _child_flow_id(settings, flow_ids_by_name)
            if child_flow_id is None:
                continue

            latest_version = latest_versions.get(child_flow_id)
            if latest_version is None:
                continue
            pair = (child_flow_id, latest_version)
            requested_versions_by_node[node_id] = pair
            requested_pairs.add(pair)

    if not requested_pairs:
        return outputs_by_node

    # Confine nested-flow resolution to flows the caller's org can actually see.
    # flow_definition_versions is a derived table with no org_id, so the SELECT
    # net cannot scope the version query below — a caller could otherwise name
    # another org's flow_id + version and read its output schema. Resolve each
    # flow_id through the org-scoped FlowDefinition first (the tenancy net, plus
    # the shared-org read fallback, applies here) and drop any pair whose flow
    # is not visible. The latest-version branch already gates this way; the
    # explicit-version branch previously did not.
    visible_flow_ids = set(
        (
            await db.execute(
                select(FlowDefinition.id).where(
                    FlowDefinition.id.in_({flow_id for flow_id, _version in requested_pairs}),
                    FlowDefinition.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    requested_pairs = {
        (flow_id, version) for flow_id, version in requested_pairs if flow_id in visible_flow_ids
    }
    if not requested_pairs:
        return outputs_by_node

    version_rows = (
        await db.execute(
            select(
                FlowDefinitionVersion.flow_id,
                FlowDefinitionVersion.version,
                FlowDefinitionVersion.definition_json,
            ).where(
                or_(
                    *[
                        and_(
                            FlowDefinitionVersion.flow_id == flow_id,
                            FlowDefinitionVersion.version == version,
                        )
                        for flow_id, version in requested_pairs
                    ]
                )
            )
        )
    ).all()

    definitions_by_pair = {
        (flow_id, version): definition
        for flow_id, version, definition in version_rows
        if isinstance(definition, dict)
    }

    for node_id, pair in requested_versions_by_node.items():
        version_record = definitions_by_pair.get(pair)
        if not isinstance(version_record, dict):
            continue

        output_defs = get_flow_output_definitions(version_record)
        if output_defs:
            outputs_by_node[node_id] = output_defs

    return outputs_by_node


# ============================================================
# Endpoint
# ============================================================


@router.get(
    "/variable-contexts",
    response_model=VariableContextResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Variable insertion candidates grouped by scope"},
        404: {"description": "Flow not found", "model": ErrorDetail},
    },
)
async def list_variable_contexts(
    org: CurrentOrg,
    flow_id: UUID | None = Query(None, description="Flow ID for flow-specific scopes"),
    node_id: str | None = Query(
        None,
        description="Node ID — when set, step outputs are filtered to topological predecessors",
    ),
    context: (
        Literal[
            "flow",
            "notification",
            "notification_template",
            "approval_template",
            "notification_step",
            "destination_message",
            "config",
            "device",
        ]
        | None
    ) = Query(None, description="Context type controls which scopes are returned"),
    db: AsyncSession = Depends(get_db),
) -> VariableContextResponse:
    """Return categorized variable insertion candidates for the UI picker.

    Without flow_id: returns global variables, secrets, run metadata, and device
    context scopes. Server environment variables are never listed: ``env()`` is
    only available in platform configuration, not in organization templates.

    With flow_id: additionally returns flow inputs and step outputs scopes derived
    from the flow definition.
    """
    return await _build_variable_contexts(
        db=db,
        org=org,
        flow_id=flow_id,
        node_id=node_id,
        context=context,
        override_definition=None,
    )


class VariableContextRequest(BaseModel):
    """Request body for POST /variable-contexts (supports in-memory graph override)."""

    flow_id: UUID | None = Field(None, description="Flow ID for flow-specific scopes")
    node_id: str | None = Field(
        None,
        description="Node ID — when set, step outputs are filtered to topological predecessors",
    )
    context: (
        Literal[
            "flow",
            "notification",
            "notification_template",
            "approval_template",
            "notification_step",
            "destination_message",
            "config",
            "device",
        ]
        | None
    ) = None
    definition_json: dict[str, Any] | None = Field(
        None,
        description=(
            "In-memory flow definition override. When provided, step outputs / flow inputs"
            " are derived from this graph instead of the persisted flow definition."
        ),
    )

    @field_validator("definition_json")
    @classmethod
    def _normalize_form_key(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """Keep an override from an older editor authoritative over the saved form.

        The override is merged key by key, so a legacy ``interface_graph`` would sit
        beside the migrated ``form`` instead of replacing it, and the picker would
        compile the last saved form rather than the edits in front of the user.
        """
        return value if value is None else normalize_form_key(value)


@router.post(
    "/variable-contexts",
    response_model=VariableContextResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Variable insertion candidates grouped by scope"},
        404: {"description": "Flow not found", "model": ErrorDetail},
    },
)
async def list_variable_contexts_post(
    body: VariableContextRequest,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> VariableContextResponse:
    """POST variant — accepts an in-memory ``definition_json`` so the picker can
    show variables from a flow graph the user is editing but has not yet saved.
    """
    return await _build_variable_contexts(
        db=db,
        org=org,
        flow_id=body.flow_id,
        node_id=body.node_id,
        context=body.context,
        override_definition=body.definition_json,
    )


async def _load_definition_for_scopes(
    db: AsyncSession,
    flow_id: UUID | None,
    override_definition: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Load the (optionally override-merged) flow definition for graph-derived scopes.

    Shared by the ``flow`` and ``notification_step`` contexts so both can derive
    step-output candidates from the same persisted/unsaved definition.
    """
    definition_json: dict[str, Any] | None = None
    if flow_id is not None:
        result = await db.execute(
            select(FlowDefinition.definition_json).where(
                FlowDefinition.id == flow_id,
                FlowDefinition.deleted_at.is_(None),
            )
        )
        row = result.one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Flow not found")
        (persisted_def,) = row
        if isinstance(persisted_def, dict):
            definition_json = persisted_def
        elif isinstance(persisted_def, str):
            try:
                definition_json = json.loads(persisted_def)
            except json.JSONDecodeError:
                logger.error("Malformed JSON in definition_json for flow %s", flow_id)
                raise HTTPException(
                    status_code=500, detail="Internal error reading flow definition"
                ) from None
        else:
            logger.error(
                "Unexpected definition_json type %s for flow %s",
                type(persisted_def).__name__,
                flow_id,
            )
            raise HTTPException(status_code=500, detail="Internal error reading flow definition")

    if override_definition is not None:
        definition_json = _merge_definition_override(definition_json, override_definition)
    return definition_json


async def _build_variable_contexts(
    *,
    db: AsyncSession,
    org: OrgContext,
    flow_id: UUID | None,
    node_id: str | None,
    context: (
        Literal[
            "flow",
            "notification",
            "notification_template",
            "approval_template",
            "notification_step",
            "destination_message",
            "config",
            "device",
        ]
        | None
    ),
    override_definition: dict[str, Any] | None,
) -> VariableContextResponse:
    ctx = context or "flow"

    # The webhook payload only splices in the already-rendered title/body, so it
    # exposes just those two placeholders.
    if ctx == "destination_message":
        return VariableContextResponse(scopes=[_build_destination_message_fields_scope()])

    scopes: list[VariableScope] = []

    if ctx == "flow":
        scopes.append(await _build_global_variables_scope(db, org))
        scopes.append(await _build_secrets_scope(db, org))
        scopes.append(_build_run_metadata_scope())
        scopes.append(_build_step_metadata_scope())
    elif ctx in (
        "config",
        "device",
        "notification",
        "notification_template",
        "approval_template",
        "notification_step",
    ):
        # Notification *destination config* fields (SMTP host, URLs, auth refs)
        # are resolved by the worker and may only reference secret() and global
        # vars -- not run metadata; env()/file() are platform configuration only.
        # Notification *message templates* additionally expose the per-event
        # fields below, since they render in a
        # single pass with the full scope; approval_template adds approval.*,
        # notification_step adds preceding step outputs.
        scopes.append(await _build_global_variables_scope(db, org))
        scopes.append(await _build_secrets_scope(db, org))

    if ctx in ("notification_template", "approval_template", "notification_step"):
        # approval.* only resolves for an approval node's own templates.
        scopes.append(
            _build_notification_event_fields_scope(include_approval=ctx == "approval_template")
        )

    # The in-flow notification handler renders with the notification context plus
    # preceding step outputs ({{ steps['node'].summary }}), so expose those too.
    if ctx == "notification_step":
        definition_json = await _load_definition_for_scopes(db, flow_id, override_definition)
        if definition_json is not None:
            predecessor_ids: set[str] | None = None
            if node_id is not None:
                predecessor_ids = _get_predecessor_ids(definition_json, node_id)
            nested_outputs_by_node = await _load_nested_flow_outputs_by_node(
                db,
                definition_json,
                predecessor_ids=predecessor_ids,
            )
            scopes.append(
                _build_step_outputs_scope(
                    definition_json,
                    predecessor_ids=predecessor_ids,
                    nested_outputs_by_node=nested_outputs_by_node,
                )
            )

    if ctx in ("flow", "device"):
        scopes.append(_build_device_context_scope())

    if ctx == "flow":
        # Flow-specific scopes derived from the (optionally override-merged) definition.
        definition_json = await _load_definition_for_scopes(db, flow_id, override_definition)
        compiled_contract: dict[str, Any] | None = (
            _compile_interface_contract(definition_json) if definition_json is not None else None
        )

        if definition_json is not None:
            scopes.insert(0, _build_used_in_flow_scope(definition_json))
            scopes.append(_build_flow_inputs_scope(definition_json, compiled_contract))
            targets_scope = _build_targets_scope(compiled_contract)
            if targets_scope.variables:
                scopes.append(targets_scope)
            scopes.append(_build_control_flow_scope(definition_json))

            predecessor_ids = None
            if node_id is not None:
                predecessor_ids = _get_predecessor_ids(definition_json, node_id)
            nested_outputs_by_node = await _load_nested_flow_outputs_by_node(
                db,
                definition_json,
                predecessor_ids=predecessor_ids,
            )
            scopes.append(
                _build_step_outputs_scope(
                    definition_json,
                    predecessor_ids=predecessor_ids,
                    nested_outputs_by_node=nested_outputs_by_node,
                )
            )

    return VariableContextResponse(scopes=scopes)


# ============================================================
# Template Validation
# ============================================================


class TemplateValidateRequest(BaseModel):
    """Request body for template dry-run validation."""

    template: str = Field(..., description="Jinja template string to validate", max_length=4096)
    flow_id: UUID | None = Field(None, description="Optional flow ID (validates step refs exist)")


class TemplateValidateResponse(BaseModel):
    """Result of template dry-run validation."""

    valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    referenced_variables: list[str] = Field(
        default_factory=list, description="Variable names referenced in the template"
    )


@router.post(
    "/variable-contexts/validate",
    response_model=TemplateValidateResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Validation result"},
    },
)
async def validate_template(
    body: TemplateValidateRequest,
    db: AsyncSession = Depends(get_db),
) -> TemplateValidateResponse:
    """Dry-run validate a Jinja template without resolving values.

    Parses the template and checks for syntax errors. When ``flow_id`` is
    provided, also verifies that referenced ``steps.<node_id>`` and
    ``inputs.<name>`` variables exist in the flow definition.
    """
    from jinja2 import TemplateSyntaxError
    from jinja2.sandbox import SandboxedEnvironment

    warnings: list[str] = []
    referenced_variables: list[str] = []

    # Parse: catch syntax errors
    env = SandboxedEnvironment()
    try:
        parsed = env.parse(body.template)
    except TemplateSyntaxError as exc:
        return TemplateValidateResponse(
            valid=False,
            errors=[f"Syntax error: {exc.message}"],
        )

    # Extract referenced variable names from the AST
    referenced_variables = sorted(_extract_template_variables(parsed))

    # Flow-aware validation
    known_step_ids: set[str] = set()
    known_input_names: set[str] = set()
    known_loop_ids: set[str] = set()
    known_run_var_names: set[str] = set()
    known_target_roles: set[str] = set()
    if body.flow_id is not None:
        result = await db.execute(
            select(FlowDefinition.definition_json).where(
                FlowDefinition.id == body.flow_id,
                FlowDefinition.deleted_at.is_(None),
            )
        )
        row = result.scalar_one_or_none()
        if row is not None:
            if isinstance(row, dict):
                defn = row
            elif isinstance(row, str):
                try:
                    defn = json.loads(row)
                except json.JSONDecodeError:
                    defn = {}
            else:
                defn = {}
            known_input_names = set(defn.get("inputs", {}).keys())
            compiled_contract = _compile_interface_contract(defn)
            if compiled_contract:
                fields = compiled_contract.get("fields", {})
                if isinstance(fields, dict):
                    for field_id, field_def in fields.items():
                        if (
                            isinstance(field_def, dict)
                            and field_def.get("routes_to") == "related_targets"
                        ):
                            # Target-routed fields are not inputs — they bind
                            # devices to a target role ({{ targets.<role> }}).
                            role = (field_def.get("role") or field_id).strip()
                            if role:
                                known_target_roles.add(role)
                            continue
                        known_input_names.add(field_id)
            for node in defn.get("graph", {}).get("nodes", []):
                # Every node type that records a StepRun with an output is a
                # legal steps.<id> reference target (e.g. steps.br.output.chosen,
                # steps.loop.output.results).
                if isinstance(node, dict) and node.get("type") in (
                    "step",
                    "approval",
                    "decision",
                    "pause",
                    "wait_window",
                    "branch",
                    "loop",
                    "set_vars",
                ):
                    nid = node.get("id")
                    if nid:
                        known_step_ids.add(nid)
                    if nid and node.get("type") == "loop":
                        known_loop_ids.add(nid)
                    if node.get("type") == "set_vars":
                        for assignment in node.get("assignments") or []:
                            if isinstance(assignment, dict):
                                assigned = assignment.get("name")
                                if isinstance(assigned, str) and assigned:
                                    known_run_var_names.add(assigned)

    # Check variable references against known flow context
    well_known = {
        "run_id",
        "step_id",
        "tags",
        "flow_name",
        "run_name",
        "vars",
        "inputs",
        "steps",
        "device",
        "devices",
        "secret",
        "env",
        "file",
        "title",
        "body",
        "severity",
        "link",
        "event_type",
        # Control-flow context: run-scoped variables ({{ run.vars.NAME }}) and
        # loop iteration state ({{ loop.index }}, {{ loops.<loop_id>.item }}).
        "run",
        "loop",
        "loops",
        # Devices bound per target role at run creation ({{ targets.<role> }}).
        "targets",
    }
    for var in referenced_variables:
        parts = var.split(".")
        root = parts[0]
        if root in well_known:
            # Validate steps.<node_id> references
            if root == "steps" and len(parts) >= 2 and known_step_ids is not None:
                step_ref = parts[1]
                if step_ref not in known_step_ids:
                    warnings.append(f"Step '{step_ref}' not found in flow definition")
            # Validate inputs.<name> references
            if root == "inputs" and len(parts) >= 2 and known_input_names is not None:
                input_ref = parts[1]
                if input_ref not in known_input_names:
                    warnings.append(f"Input '{input_ref}' not found in flow definition")
            # Validate targets.<role> references. Only when the flow's contract
            # declares target roles — related_targets can also arrive via raw
            # API payloads with roles no form field declares, and those must
            # not warn spuriously.
            if root == "targets" and len(parts) >= 2 and known_target_roles:
                role_ref = parts[1]
                if role_ref not in known_target_roles:
                    warnings.append(f"Target role '{role_ref}' not found in flow definition")
            # Validate loops.<loop_id> references (needs the flow definition,
            # like the run.vars check below — flow-less lint stays quiet).
            if root == "loops" and len(parts) >= 2 and body.flow_id is not None:
                loop_ref = parts[1]
                if loop_ref not in known_loop_ids:
                    warnings.append(f"Loop '{loop_ref}' not found in flow definition")
            # Validate run.* references: only the vars namespace exists, and a
            # run.vars name should be set by some Set Variables node. The name
            # check needs the flow definition, so it is gated on flow_id —
            # unsaved graphs lint without one and must not warn spuriously.
            if root == "run" and len(parts) >= 2 and parts[1] != "vars":
                warnings.append(
                    f"Unknown run namespace 'run.{parts[1]}' (only run.vars.* is available)"
                )
            if (
                root == "run"
                and len(parts) >= 3
                and parts[1] == "vars"
                and body.flow_id is not None
                and parts[2] not in known_run_var_names
            ):
                warnings.append(f"Run variable '{parts[2]}' is not set by any Set Variables node")
        else:
            warnings.append(f"Unknown variable '{root}'")

    return TemplateValidateResponse(
        valid=True,
        errors=[],
        warnings=warnings,
        referenced_variables=referenced_variables,
    )


def _extract_template_variables(parsed: Any) -> set[str]:
    """Extract top-level variable names from a parsed Jinja AST."""
    from jinja2 import nodes

    variables: set[str] = set()

    # Walk top-level, building dotted names (e.g. steps.check_ssh.summary)
    def _extract_dotted(node: Any) -> str | None:
        if isinstance(node, nodes.Name):
            return node.name
        if isinstance(node, nodes.Getattr):
            parent = _extract_dotted(node.node)
            if parent:
                return f"{parent}.{node.attr}"
        if isinstance(node, nodes.Getitem):
            parent = _extract_dotted(node.node)
            if parent and isinstance(node.arg, nodes.Const) and isinstance(node.arg.value, str):
                return f"{parent}.{node.arg.value}"
        return None

    for node in parsed.body:
        for child in node.iter_child_nodes() if hasattr(node, "iter_child_nodes") else []:
            _collect_names(child, variables, _extract_dotted)

    return variables


def _collect_names(node: Any, variables: set[str], extract_dotted: Any) -> None:
    """Recursively collect variable references from Jinja AST nodes."""
    from jinja2 import nodes

    dotted = extract_dotted(node)
    if dotted:
        variables.add(dotted)
        return

    if isinstance(node, nodes.Name):
        variables.add(node.name)
        return

    if isinstance(node, nodes.Call):
        # Don't descend into function call names (secret, env, etc.)
        # but do check their arguments
        for arg in node.args:
            _collect_names(arg, variables, extract_dotted)
        for kwarg in node.kwargs:
            _collect_names(kwarg.value, variables, extract_dotted)
        return

    if hasattr(node, "iter_child_nodes"):
        for child in node.iter_child_nodes():
            _collect_names(child, variables, extract_dotted)
