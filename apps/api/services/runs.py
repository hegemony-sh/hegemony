# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run creation helpers shared across API endpoints."""

import dataclasses
import json
import logging
from collections.abc import Iterable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, overload
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from ..schemas import CompiledField, CompiledInterfaceContract

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import RunStatus
from packages.core.defaults import DEFAULT_DEVICE_PLATFORM
from packages.core.enums import (
    EventKind,
    FlowGraphNodeType,
    InterfaceProblemSeverity,
    RunTriggerSource,
    ScheduleStatus,
    ScheduleType,
    WebhookAuthMode,
)
from packages.core.settings import get_settings
from packages.core.targeting import StepTargetsResolvedByNode

from ..models import (
    Device,
    FlowDefinition,
    FlowDefinitionVersion,
    Organization,
    Run as RunModel,
    RunTarget,
    Schedule as ScheduleModel,
    Site,
    StepRun,
    WebhookEndpoint as WebhookEndpointModel,
)
from ..schemas import CreateRunResponse, InterfaceGraph, RunCreate
from ..target_resolver import resolve_targets
from ..temporal_client import TASK_QUEUE, get_temporal_client
from ..tenancy import OrgContext
from ..tenancy_orm import org_read_filter
from ..utils import generate_unique_name
from .flow_interface import compile_interface_graph, get_registry
from .flow_interface.base import RequestContext
from .flow_interface.resolver import (
    build_resolved_snapshot,
    resolve_contract_inputs,
)
from .flow_interface.target_queries import (
    QUERY_KEY,
    check_total_targets,
    field_allows_query,
    is_query_value,
    parse_target_query,
    query_limit,
    resolve_target_query,
)
from .flow_interface.targets import (
    build_target_selections,
    coerce_device_ids,
    filter_active_related_targets,
    filter_available_target_field_related_targets,
    validate_target_field_membership,
    validate_target_field_rules,
    validate_target_fields,
)
from .manual_run_policy import enforce_manual_run_allowed
from .run_events import (
    RunTriggerOrigin,
    append_run_event,
    append_run_finished_event,
    append_run_started_event,
)
from .run_input_templates import (
    LITERAL_INPUT_SOURCES,
    literal_input_keys,
    refuse_unpermitted_templates,
    resolved_file_input_keys,
)
from .run_limits import enforce_run_limits
from .run_sources import (
    RunSourceError,
    delete_objects,
    describe_sources,
    resolve_run_sources,
    source_objects,
)

logger = logging.getLogger(__name__)

# Graph keys that exist only for the editor canvas. They are kept out of the
# workflow input so canvas notes never grow the Temporal history.
_CANVAS_ONLY_GRAPH_KEYS = frozenset({"annotations"})


def graph_for_engine(graph: dict[str, Any]) -> dict[str, Any]:
    """Return ``graph`` without its canvas-only keys (a shallow copy)."""
    return {key: value for key, value in graph.items() if key not in _CANVAS_ONLY_GRAPH_KEYS}


def _normalize_related_targets_json(related_targets: dict[str, Any] | None) -> dict[str, list[str]]:
    """Normalize related-target payloads for stable idempotency comparison."""
    if not isinstance(related_targets, dict):
        return {}

    normalized: dict[str, list[str]] = {}
    for role, raw_values in related_targets.items():
        if not isinstance(role, str):
            continue
        if not isinstance(raw_values, list):
            continue
        normalized_values: set[str] = set()
        for value in raw_values:
            if value is None:
                continue
            value_str = str(value).strip()
            if value_str:
                normalized_values.add(value_str)
        normalized[role] = sorted(normalized_values)
    return normalized


def _child_run_matches_request(
    run: RunModel,
    *,
    flow_id: UUID,
    flow_definition_version: int,
    version_pinned: bool,
    parent_run_id: UUID | None,
    params: dict[str, Any],
    related_targets: dict[str, list[UUID]],
) -> bool:
    """Return true when an existing child run matches an idempotent replay."""
    stored_related_targets = _normalize_related_targets_json(run.related_targets_json)
    requested_related_targets = _normalize_related_targets_json(related_targets)
    return (
        run.flow_id == flow_id
        and (not version_pinned or run.flow_definition_version == flow_definition_version)
        and run.parent_run_id == parent_run_id
        and run.params_json == params
        and stored_related_targets == requested_related_targets
    )


#: How far up a site tree the run snapshot walks; mirrors the depth limit
#: device attributes use, and ends the walk on a cycle or a missing parent.
_MAX_SITE_DEPTH = 12


async def device_site_refs(db: AsyncSession, devices: Iterable[Device]) -> dict[Any, dict]:
    """Site identity for each device's site: ``{site_id: {id, name, path}}``.

    ``path`` joins the site tree's names from the root, ``/``-separated, the
    same spelling Configuration Exchange uses (``emea/nl/ams01``). Tools that
    group devices by site (an Ansible inventory's site groups) read it from the
    run snapshot, since the worker never queries inventory. Best-effort: a
    parent the run cannot see ends the path where it is.
    """
    wanted = {device.site_id for device in devices if getattr(device, "site_id", None)}
    if not wanted:
        return {}
    sites: dict[Any, Site] = {}
    pending = set(wanted)
    for _ in range(_MAX_SITE_DEPTH):
        if not pending:
            break
        rows = (
            (await db.execute(select(Site).where(Site.id.in_(pending), Site.deleted_at.is_(None))))
            .scalars()
            .all()
        )
        for row in rows:
            sites[row.id] = row
        pending = {row.parent_id for row in rows if row.parent_id and row.parent_id not in sites}

    refs: dict[Any, dict] = {}
    for site_id in wanted:
        site = sites.get(site_id)
        if site is None:
            continue
        parts = [site.name]
        seen = {site.id}
        current = site
        while current.parent_id and current.parent_id in sites:
            current = sites[current.parent_id]
            if current.id in seen:
                break
            seen.add(current.id)
            parts.insert(0, current.name)
        refs[site_id] = {"id": str(site.id), "name": site.name, "path": "/".join(parts)}
    return refs


def build_device_data(device: Device, *, site: dict | None = None) -> dict:
    """Build device data dict for workflow payload.

    Access refs are kept under ``access_config`` so protocol-specific access
    data does not leak into the device root. If no access ref is assigned, the
    worker will raise a clear error when SSH access refs are actually needed at
    runtime. ``site`` is the device's site identity from
    :func:`device_site_refs` (``None`` when the device has no site).
    """
    from .inventory.device_data import device_inventory_data
    from .inventory.tags import effective_tags

    access_config = deepcopy(getattr(device, "access_config", None) or {})
    inventory = device_inventory_data(device)
    return {
        "attributes": inventory["attributes"],
        "relationships": inventory["relationships"],
        "hostname": getattr(device, "hostname", None),
        "mgmt_ips": deepcopy(getattr(device, "mgmt_ips", None) or []),
        "tags": deepcopy(
            effective_tags(getattr(device, "tags", None), getattr(device, "tags_local", None))
        ),
        "id": str(device.id),
        "name": device.name,
        "display_name": getattr(device, "display_name", None),
        "site": deepcopy(site) if site else None,
        "mgmt_host": device.mgmt_host,
        "mgmt_port": device.mgmt_port,
        "platform": str(
            getattr(device.platform, "value", device.platform) or DEFAULT_DEVICE_PLATFORM
        ),
        "provider_id": getattr(device, "provider_id", "local"),
        "external_id": getattr(device, "external_id", None),
        "access_config": access_config if isinstance(access_config, dict) else {},
    }


async def _capture_triggers_snapshot(
    db: AsyncSession,
    flow: FlowDefinition,
) -> dict[str, Any]:
    """Record the flow's trigger configuration as it stands right now.

    Schedules and webhooks are live configuration with no version of their
    own, so a finished run has no other way to show what could start it at
    the time it ran. ``committed_version`` travels with the entries because an
    unpinned trigger follows "latest committed", and that answer moves.
    """
    schedules = (
        (
            await db.execute(
                select(ScheduleModel).where(
                    ScheduleModel.flow_id == flow.id,
                    ScheduleModel.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    webhooks = (
        (
            await db.execute(
                select(WebhookEndpointModel).where(
                    WebhookEndpointModel.flow_id == flow.id,
                    WebhookEndpointModel.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    triggers: list[dict[str, Any]] = []
    for schedule in schedules:
        if schedule.schedule_type == ScheduleType.ONE_TIME:
            summary = "One-time"
        elif schedule.cron_expression:
            summary = f"Cron (UTC): {schedule.cron_expression}"
        elif schedule.interval_seconds:
            summary = f"Every {schedule.interval_seconds}s"
        else:
            summary = "Recurring"
        triggers.append(
            {
                "kind": "schedule",
                "id": str(schedule.id),
                "name": schedule.name,
                "active": schedule.status == ScheduleStatus.ACTIVE,
                "version_pin": schedule.flow_definition_version,
                "summary": summary,
            }
        )
    for webhook in webhooks:
        triggers.append(
            {
                "kind": "webhook",
                "id": str(webhook.id),
                "name": webhook.name,
                "active": webhook.enabled,
                "version_pin": webhook.flow_version,
                "summary": {
                    WebhookAuthMode.BEARER: "Webhook · Bearer",
                    WebhookAuthMode.HMAC_SHA512: "Webhook · HMAC-SHA512",
                }.get(webhook.auth_mode, "Webhook · HMAC"),
            }
        )

    triggers.sort(key=lambda item: (item["kind"], item["name"]))
    return {
        "captured_at": datetime.now(UTC).isoformat(),
        "committed_version": flow.committed_version,
        "triggers": triggers,
    }


@dataclass
class _PinnedSources:
    """The run sources a run creation stored, and whether its run committed."""

    run_id: UUID | None = None
    # (bucket, key) per archive: plain values, readable after a rollback.
    objects: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    committed: bool = False


async def _discard_pinned_sources(db: AsyncSession, pinned: _PinnedSources) -> None:
    """Remove a failed run creation's archives, unless its run did commit.

    A failure at commit time leaves the outcome unknown: the run row may exist.
    Only when the database says it does not are the archives removed; when it
    cannot say, they stay (an orphan object is better than a run whose sources
    are gone).
    """
    if not pinned.objects or pinned.committed:
        return
    with suppress(Exception):
        await db.rollback()
    try:
        exists = await db.scalar(select(RunModel.id).where(RunModel.id == pinned.run_id))
    except Exception:
        logger.warning(
            "run_sources_kept_after_unknown_outcome", extra={"run_id": str(pinned.run_id)}
        )
        return
    if exists is None:
        await delete_objects(pinned.objects)


async def create_run_from_request(
    db: AsyncSession,
    request: RunCreate,
    created_by: str | None = None,
    user_subject: str | None = None,
    user_roles: list[str] | None = None,
    parent_run_id: UUID | None = None,
    parent_step_run_id: UUID | None = None,
    org: OrgContext | None = None,
    run_org_id: UUID | None = None,
    trigger_source: RunTriggerSource = RunTriggerSource.MANUAL,
    force_manual: bool = False,
    trigger_origin: RunTriggerOrigin | None = None,
    may_template_inputs: bool = False,
    step_mode: bool = False,
) -> CreateRunResponse:
    """Create and start a run; see ``_create_run_from_request``.

    This wrapper owns one guarantee: run sources stored for a run that never
    committed are removed again, whatever made the creation fail.
    """
    pinned = _PinnedSources()
    try:
        return await _create_run_from_request(
            db,
            request,
            created_by=created_by,
            user_subject=user_subject,
            user_roles=user_roles,
            parent_run_id=parent_run_id,
            parent_step_run_id=parent_step_run_id,
            org=org,
            run_org_id=run_org_id,
            trigger_source=trigger_source,
            force_manual=force_manual,
            trigger_origin=trigger_origin,
            may_template_inputs=may_template_inputs,
            step_mode=step_mode,
            pinned=pinned,
        )
    except BaseException:
        await _discard_pinned_sources(db, pinned)
        raise


async def _create_run_from_request(
    db: AsyncSession,
    request: RunCreate,
    created_by: str | None = None,
    user_subject: str | None = None,
    user_roles: list[str] | None = None,
    parent_run_id: UUID | None = None,
    parent_step_run_id: UUID | None = None,
    org: OrgContext | None = None,
    run_org_id: UUID | None = None,
    trigger_source: RunTriggerSource = RunTriggerSource.MANUAL,
    force_manual: bool = False,
    trigger_origin: RunTriggerOrigin | None = None,
    may_template_inputs: bool = False,
    step_mode: bool = False,
    *,
    pinned: _PinnedSources,
) -> CreateRunResponse:
    """Create and start a run from a request payload.

    ``user_roles`` carries the caller's roles into field-type resolution
    (RBAC-aware plugins); system-triggered runs (schedules, webhooks) pass none.
    ``user_subject`` carries the stable principal subject for audit-aware
    resolution; falls back to ``created_by`` for system-triggered runs.

    ``trigger_source`` says what is starting the run, and decides whether a
    flow that refuses hand-started runs admits this one (see
    :mod:`apps.api.services.manual_run_policy`). It defaults to ``MANUAL``
    deliberately, so that a caller added later and left unlabelled is gated
    rather than waved through; do not "simplify" that away. ``force_manual``
    carries an admin's decision to start such a run anyway -- the route that
    has the principal is what checks they may (see
    :func:`apps.api.routers.runs.create_run`).

    ``step_mode`` starts the run in step mode: it pauses before each step
    node until someone turns that off. Only the route sets it, after checking
    the caller holds ``run:debug``.

    ``may_template_inputs`` says whether the caller of a manual run may put
    templates in its inputs (see :mod:`apps.api.services.run_input_templates`);
    only the route knows, because only it has the principal. Inputs from a
    webhook or a parent flow are data and never rendered, whatever it says.

    The run's event log opens with how it was started: ``trigger_source``,
    ``created_by`` as the person for a hand-started run, and
    ``trigger_origin`` naming the schedule or webhook endpoint it came from.

    ``org`` is the caller's active organization when triggered from an API
    route (constrains the flow lookup). Server-derived callers pass
    ``run_org_id`` instead: the owning schedule's or webhook endpoint's org.

    The run executes as its CONSUMER's organization: ``org`` (API),
    ``run_org_id`` (schedule/webhook), the parent run's org (nested), or the
    flow's own org as the legacy fallback. A flow from the designated shared
    org (settings.shared_org_slug) therefore runs with the consumer's
    devices, variables and secret namespace — the shared org owns templates,
    never execution. For plain single-org flows every path still yields
    run org == flow org.
    """
    if parent_step_run_id is not None and parent_run_id is None:
        raise HTTPException(
            status_code=400,
            detail="parent_run_id is required when parent_step_run_id is provided",
        )

    if parent_run_id is not None:
        await _ensure_nested_run_allowed(
            db,
            child_flow_id=request.flow_id,
            parent_run_id=parent_run_id,
        )
        if parent_step_run_id is not None:
            parent_step = (
                await db.execute(
                    select(StepRun).where(
                        StepRun.id == parent_step_run_id,
                        StepRun.run_id == parent_run_id,
                    )
                )
            ).scalar_one_or_none()
            if parent_step is None:
                raise HTTPException(
                    status_code=400,
                    detail="parent_step_run_id does not belong to parent_run_id",
                )

    existing_nested_run: RunModel | None = None
    if parent_step_run_id is not None:
        existing_nested_run = (
            await db.execute(
                select(RunModel).where(RunModel.parent_step_run_id == parent_step_run_id)
            )
        ).scalar_one_or_none()

    if existing_nested_run is not None:
        if existing_nested_run.flow_id != request.flow_id:
            raise HTTPException(
                status_code=409,
                detail="parent_step_run_id already belongs to a different child run",
            )
        if (
            request.version is not None
            and existing_nested_run.flow_definition_version != request.version
        ):
            raise HTTPException(
                status_code=409,
                detail="parent_step_run_id already belongs to a different child run",
            )
        if (
            existing_nested_run.flow_id is None
            or existing_nested_run.flow_definition_version is None
        ):
            raise HTTPException(
                status_code=409,
                detail="parent_step_run_id already belongs to a different child run",
            )
        definition_to_execute = await _load_run_definition_snapshot(
            db,
            flow_id=existing_nested_run.flow_id,
            flow_definition_version=existing_nested_run.flow_definition_version,
        )
        contract = _load_flow_contract(
            definition_to_execute,
            flow_id=existing_nested_run.flow_id,
        )
        (
            effective_related_targets,
            effective_params,
            _related_devices_map,
            _resolved_inputs,
            _submitted_inputs_json,
            _resolved_inputs_snapshot_json,
        ) = await _prepare_run_request_payload(
            db,
            contract=contract,
            related_targets=request.related_targets,
            params=request.params,
            created_by=created_by,
            user_subject=user_subject,
            user_roles=user_roles,
            run_id=existing_nested_run.id,
            flow_id=request.flow_id,
            flow_definition_version=existing_nested_run.flow_definition_version,
            run_org_id=existing_nested_run.org_id,
            trigger_source=trigger_source,
            may_template_inputs=may_template_inputs,
            # A replay of the same query is the same request even if the
            # inventory has changed since: it gets the child's targets back.
            replay_query_targets=_stored_query_targets(existing_nested_run, contract),
            check_device_rules=False,
        )
        if not _child_run_matches_request(
            existing_nested_run,
            flow_id=request.flow_id,
            flow_definition_version=(
                request.version
                if request.version is not None
                else existing_nested_run.flow_definition_version
            ),
            version_pinned=request.version is not None,
            parent_run_id=parent_run_id,
            params=effective_params,
            related_targets=effective_related_targets,
        ):
            raise HTTPException(
                status_code=409,
                detail="parent_step_run_id already belongs to a different child run",
            )
        return CreateRunResponse(
            run_id=existing_nested_run.id,
            workflow_id=existing_nested_run.workflow_id,
        )

    flow_query = select(FlowDefinition).where(FlowDefinition.id == request.flow_id)
    if org is not None:
        # Interactive callers may run their own org's flows and — when the
        # shared-org read fallback is active — the shared org's flows.
        flow_query = flow_query.where(org_read_filter(FlowDefinition, org))
    result = await db.execute(flow_query)
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    if flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow has been deleted")

    # Does this flow accept a run started by hand? Checked here, before the git
    # freshness pull below and before the row lock enforce_run_limits takes:
    # there is no point fetching a repository or queueing behind other
    # admissions for a run that cannot start. Non-manual triggers return
    # immediately, so schedules, webhooks and nested runs are unaffected.
    enforce_manual_run_allowed(flow, trigger_source=trigger_source, override=force_manual)

    # Consumer-org determination (see docstring). Server-derived callers
    # that passed neither org nor run_org_id derive it from the parent run
    # (nested) or fall back to the flow's own org (legacy in-flight paths).
    if org is not None:
        run_org_id = org.org_id
    elif run_org_id is None:
        if parent_run_id is not None:
            run_org_id = await db.scalar(
                select(RunModel.org_id).where(RunModel.id == parent_run_id)
            )
        if run_org_id is None:
            run_org_id = flow.org_id

    if run_org_id is None:  # pragma: no cover - org/parent/flow.org_id always resolve one
        raise HTTPException(status_code=500, detail="Unable to resolve run organization")

    if flow.org_id != run_org_id:
        # Cross-org execution is legal only for the designated shared org's
        # flows; anything else reads as "not found" (never disclose
        # existence in another tenant). Interactive callers were already
        # constrained by the read filter above — this is the fail-closed
        # guard for the server-derived paths.
        from .shared_org import resolve_shared_org_id

        if flow.org_id != await resolve_shared_org_id(db):
            raise HTTPException(status_code=404, detail="Flow not found")

    # On-run freshness check: sync from git if stale. Only for
    # flows the consumer org owns: syncing would mutate the flow row, and
    # shared-org rows are read-only outside their org — the shared org's
    # own runs and pushes keep its flows fresh.
    version_pinned = request.version is not None
    if flow.org_id == run_org_id:
        from .sync.flow_git.pull import ensure_flow_fresh_for_run

        await ensure_flow_fresh_for_run(
            db,
            flow=flow,
            requested_by=created_by,
            version_pinned=version_pinned,
        )

    version_to_run = request.version or flow.committed_version
    if version_to_run is None:
        raise HTTPException(
            status_code=400,
            detail="Flow has no committed version. Commit the flow first.",
        )

    definition_to_execute = await _load_run_definition_snapshot(
        db,
        flow_id=flow.id,
        flow_definition_version=version_to_run,
    )

    # Pin the sources the steps name before the run exists: a source that
    # cannot be resolved refuses the run, and the run never starts on files
    # other than the ones its event log names. Done before the admission
    # limits below, whose flow-row lock lasts until the run commits: a slow
    # Git remote or file store must not hold up every other admission for the flow.
    # create_run_from_request removes these archives if the run never commits.
    run_id = uuid4()
    pinned.run_id = run_id
    try:
        run_sources = await resolve_run_sources(
            db,
            run_id=run_id,
            org_id=run_org_id,
            definition=definition_to_execute,
            flow_org_id=flow.org_id,
        )
    except RunSourceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    pinned.objects = source_objects(run_sources)

    # Admission limits (concurrency / rate / cooldown) authored on the flow.
    # Checked before any input work so an at-capacity flow fails fast, and
    # before the run row exists so a rejected attempt leaves no trace.
    await enforce_run_limits(
        db,
        flow_id=flow.id,
        org_id=run_org_id,
        definition=definition_to_execute,
        parent_run_id=parent_run_id,
    )

    # Compile the interface contract for the definition being executed (the
    # interface graph is versioned inside definition_json, so a pinned version
    # resolves against its own snapshot). Compile errors reject the run.
    contract = _load_flow_contract(definition_to_execute, flow_id=flow.id)

    # The run belongs to its consumer org; resolve the slug for the Temporal
    # workflow-id prefix and input/memo so runs are traceable and isolable
    # per organization (shared namespace + task queue).
    if org is not None:
        org_slug = org.org_slug
    else:
        # Non-interactive triggers (schedules, webhooks, nested runs) resolve
        # the consumer org here. Keep this on the request's own session/txn: it
        # is a single indexed PK lookup, and the org TTL cache uses a separate
        # session factory that would break transactional consistency here.
        org_slug = (
            await db.scalar(select(Organization.slug).where(Organization.id == run_org_id))
        ) or "default"
    workflow_id = f"{org_slug}--{run_id}"

    (
        effective_related_targets,
        effective_params,
        related_devices_map,
        resolved_inputs,
        submitted_inputs_json,
        resolved_inputs_snapshot_json,
    ) = await _prepare_run_request_payload(
        db,
        contract=contract,
        related_targets=request.related_targets,
        params=request.params,
        created_by=created_by,
        user_subject=user_subject,
        user_roles=user_roles,
        run_id=run_id,
        flow_id=flow.id,
        flow_definition_version=version_to_run,
        run_org_id=run_org_id,
        trigger_source=trigger_source,
        may_template_inputs=may_template_inputs,
    )

    # Authoritative input resolution via the interface contract: conditions,
    # defaults, coercion, validation rules. Persists the raw submission and a
    # provenance snapshot for audit.

    target_devices_by_role_data: dict[str, list[dict]] = {}
    run_targets_to_persist: list[RunTarget] = []
    site_refs = await device_site_refs(db, related_devices_map.values())
    queries_by_role = _target_queries_by_role(contract, submitted_inputs_json)

    for role, device_ids in effective_related_targets.items():
        target_devices_by_role_data[role] = []
        target_attrs: dict[str, Any] = (
            {"source": "query", QUERY_KEY: queries_by_role[role], "matched": len(device_ids)}
            if role in queries_by_role
            else {"source": "related_targets"}
        )
        for device_id in device_ids:
            device = related_devices_map.get(device_id)
            if device:
                device_data = build_device_data(
                    device, site=site_refs.get(getattr(device, "site_id", None))
                )
                target_devices_by_role_data[role].append(device_data)
                run_targets_to_persist.append(
                    RunTarget(
                        run_id=run_id,
                        step_id=None,
                        target_role=role,
                        selector_type="role",
                        selector_index=None,
                        device_id=device.id,
                        provider_id=getattr(device, "provider_id", "local"),
                        external_id=getattr(device, "external_id", None),
                        display_name=getattr(device, "display_name", None) or device.name,
                        attrs=target_attrs,
                    )
                )

    display_targets: dict[str, list[str]] = {}
    for role, devices_data in target_devices_by_role_data.items():
        if devices_data:
            display_targets[role] = [d["name"] for d in devices_data]

    run_name = request.name if request.name else generate_unique_name("run")

    step_targets_resolved: StepTargetsResolvedByNode = {}

    graph = definition_to_execute.get("graph")
    if not graph:
        raise HTTPException(
            status_code=400,
            detail="Flow definition must have a graph. V1 linear steps are no longer supported.",
        )

    nodes = graph.get("nodes", [])
    for node in nodes:
        node_id = node.get("id")
        node_type = node.get("type")
        if node_type in (
            FlowGraphNodeType.STEP.value,
            FlowGraphNodeType.APPROVAL.value,
            FlowGraphNodeType.DECISION.value,
            FlowGraphNodeType.PAUSE.value,
            FlowGraphNodeType.WAIT_WINDOW.value,
        ):
            target_selectors = node.get("target_selectors", [])
            # The resolver is the single source of truth: role selectors
            # contribute nothing (devices come from related_targets at run
            # start); ip selectors produce a deduped {ips: [...]} payload the
            # worker consumes directly. Skip pure-role steps entirely so the
            # worker's role fallback engages without an empty shadow entry.
            if target_selectors:
                try:
                    target_resolution = await resolve_targets(
                        target_selectors,
                        run_id=run_id,
                        step_id=node_id,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if target_resolution.get("ips"):
                    step_targets_resolved[node_id] = target_resolution

    # De-duplicate run targets by stable identity key
    deduped_targets: list[RunTarget] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for target in run_targets_to_persist:
        key = (
            target.step_id,
            target.target_role,
            target.selector_type,
            target.selector_index,
            str(target.device_id) if target.device_id else None,
            target.provider_id,
            target.external_id,
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped_targets.append(target)

    run = RunModel(
        id=run_id,
        name=run_name,
        # The run belongs to its consumer organization (== flow org for
        # everything except shared-org flows; see the docstring).
        org_id=run_org_id,
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        flow_definition_version=version_to_run,
        workflow_id=workflow_id,
        status=RunStatus.PENDING,
        parent_run_id=parent_run_id,
        parent_step_run_id=parent_step_run_id,
        related_targets_json={
            k: [str(v) for v in vs] for k, vs in effective_related_targets.items()
        },
        display_targets_json=display_targets,
        params_json=effective_params,
        resolved_inputs_json=resolved_inputs,
        submitted_inputs_json=submitted_inputs_json,
        resolved_inputs_snapshot_json=resolved_inputs_snapshot_json,
        step_targets_resolved_json=step_targets_resolved,
        triggers_snapshot_json=await _capture_triggers_snapshot(db, flow),
        created_at=datetime.now(UTC),
        created_by=created_by,
        step_mode=step_mode,
    )
    db.add(run)
    if deduped_targets:
        db.add_all(deduped_targets)

    try:
        # Written with the run row, before the workflow can write anything,
        # so it is always the first line of the run's event log.
        await db.flush()
        await append_run_started_event(
            db,
            run,
            trigger_source=trigger_source,
            actor=created_by,
            origin=trigger_origin,
            manual_run_override=(
                force_manual
                and trigger_source == RunTriggerSource.MANUAL
                and not flow.manual_runs_enabled
            ),
        )
        if run_sources:
            db.add_all(run_sources)
            await append_run_event(
                db,
                run.id,
                kind=EventKind.LOG,
                message=describe_sources(run_sources),
                attrs={
                    "run_sources": [
                        {
                            "kind": s.kind,
                            "repository": s.repository_name,
                            "ref": s.resolved_ref,
                            "path": s.path,
                            "commit_sha": s.commit_sha,
                            "file_count": s.file_count,
                        }
                        for s in run_sources
                    ]
                },
            )
        await db.commit()
        pinned.committed = True
    except IntegrityError:
        # A conflict means the run row was not written: its archives go now,
        # also when an existing nested run is returned instead.
        await db.rollback()
        await delete_objects(pinned.objects)
        pinned.objects = []
        if parent_step_run_id is not None:
            existing_nested_run = (
                await db.execute(
                    select(RunModel).where(RunModel.parent_step_run_id == parent_step_run_id)
                )
            ).scalar_one_or_none()
            if existing_nested_run is not None and _child_run_matches_request(
                existing_nested_run,
                flow_id=flow.id,
                flow_definition_version=version_to_run,
                version_pinned=version_pinned,
                parent_run_id=parent_run_id,
                params=effective_params,
                related_targets=effective_related_targets,
            ):
                return CreateRunResponse(
                    run_id=existing_nested_run.id,
                    workflow_id=existing_nested_run.workflow_id,
                )
        raise HTTPException(status_code=409, detail="Run creation conflict") from None
    await db.refresh(run)

    logger.info(
        json.dumps(
            {
                "action": "create_run",
                "run_id": str(run_id),
                "flow_id": str(flow.id),
                "flow_name": flow.name,
                "node_count": len(nodes),
            }
        )
    )

    # Stamp the active shared org's slug (if any) into the workflow input so
    # the worker can admit the shared secret namespace without env or DB
    # access of its own. Snapshotted per run: consistent for the run's
    # lifetime even if the designation changes mid-flight. Under
    # HEGEMONY_SHARED_ORG_SECRET_SCOPE=shared_resources (the default) the
    # namespace is admitted only when this run actually touches shared
    # resources - a shared-org flow, a shared-org device the run executes
    # against, or a shared-org destination the flow notifies - so a tenant's
    # own flow on its own devices cannot read shared-org secret values. The
    # devices come from the pruned effective targets, never from every device
    # the request named: a shared device parked in a hidden or disabled
    # target field is not executed against and must not unlock the namespace.
    from .notifications import flow_notification_destination_org_ids
    from .shared_org import (
        SHARED_SECRET_SCOPE_SHARED_RESOURCES,
        resolve_shared_org,
        shared_secret_namespace_admitted,
    )

    shared_org_slug = ""
    shared = await resolve_shared_org(db)
    if shared is not None:
        shared_id, shared_slug = shared
        secret_scope = get_settings().shared_org_secret_scope
        resource_org_ids: list[UUID] = [
            related_devices_map[device_id].org_id
            for device_ids in effective_related_targets.values()
            for device_id in device_ids
            if device_id in related_devices_map
        ]
        if secret_scope == SHARED_SECRET_SCOPE_SHARED_RESOURCES:
            # The worker dispatches run-lifecycle notifications with this same
            # stamp, so the destinations the flow is subscribed to notify are
            # resources the run touches (API-dispatched events re-check per
            # dispatch with the destinations of that event).
            resource_org_ids.extend(
                await flow_notification_destination_org_ids(db, flow.id, org_id=run_org_id)
            )
        if shared_secret_namespace_admitted(
            scope=secret_scope,
            shared_org_id=shared_id,
            run_org_id=run_org_id,
            flow_org_id=flow.org_id,
            resource_org_ids=resource_org_ids,
        ):
            shared_org_slug = shared_slug

    try:
        client = await get_temporal_client()
        handle = await client.start_workflow(
            "FlowExecutionWorkflow",
            {
                "run_id": str(run_id),
                "org_id": str(run_org_id),
                "org_slug": org_slug,
                "shared_org_slug": shared_org_slug,
                "flow_id": str(flow.id),
                "flow_name": flow.name,
                "flow_version": flow.version,
                "run_name": run_name,
                "graph": graph_for_engine(graph),
                "step_timeout_seconds": definition_to_execute.get("step_timeout_seconds"),
                "network_policy": definition_to_execute.get("network_policy"),
                "execution_affinity": definition_to_execute.get(
                    "execution_affinity", "distributed"
                ),
                "execution_worker": definition_to_execute.get("execution_worker") or "",
                "target_devices_by_role": target_devices_by_role_data,
                "params": effective_params,
                "resolved_inputs": resolved_inputs,
                "literal_input_keys": sorted(
                    {
                        *(
                            literal_input_keys(effective_params)
                            if trigger_source in LITERAL_INPUT_SOURCES
                            else []
                        ),
                        # Files the API looked up: their names and metadata
                        # are data, never templates.
                        *resolved_file_input_keys(_field_types(contract), resolved_inputs),
                    }
                ),
                "step_targets_resolved": step_targets_resolved,
                # Sent only when on, so a worker from before step mode still
                # takes every other run's input.
                **({"step_mode": True} if step_mode else {}),
            },
            id=workflow_id,
            task_queue=TASK_QUEUE,
            memo={"org_id": str(run_org_id), "org_slug": org_slug},
        )

        run.temporal_run_id = handle.result_run_id
        try:
            await db.commit()
        except Exception as commit_exc:
            logger.warning(
                "Workflow started (temporal_run_id=%s) but failed to persist temporal_run_id: %s",
                handle.result_run_id,
                commit_exc,
            )
            raise HTTPException(
                status_code=500,
                detail="Workflow started but failed to persist run metadata",
            ) from commit_exc

        logger.info(
            json.dumps(
                {
                    "action": "workflow_started",
                    "run_id": str(run_id),
                    "workflow_id": workflow_id,
                    "temporal_run_id": handle.result_run_id,
                }
            )
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to start workflow: %s", exc)
        run.status = RunStatus.FAILED
        run.error_message = f"Failed to start workflow: {exc}"
        await append_run_finished_event(db, run, error=run.error_message)
        await db.commit()
        raise HTTPException(status_code=500, detail=f"Failed to start workflow: {exc}") from exc

    return CreateRunResponse(run_id=run_id, workflow_id=workflow_id)


async def _ensure_nested_run_allowed(
    db: AsyncSession,
    *,
    child_flow_id: UUID,
    parent_run_id: UUID,
    max_depth: int = 16,
) -> None:
    """Reject recursive or excessively deep nested-flow chains."""
    current_id: UUID | None = parent_run_id
    seen: set[UUID] = set()
    depth = 0

    while current_id is not None:
        if current_id in seen:
            raise HTTPException(status_code=409, detail="Nested flow lineage cycle detected")
        seen.add(current_id)

        row = (
            await db.execute(
                select(RunModel.id, RunModel.flow_id, RunModel.parent_run_id).where(
                    RunModel.id == current_id
                )
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Parent run not found")

        _run_id, ancestor_flow_id, ancestor_parent_run_id = row
        if ancestor_flow_id == child_flow_id:
            raise HTTPException(status_code=409, detail="Nested flow recursion detected")

        depth += 1
        if depth >= max_depth:
            raise HTTPException(status_code=409, detail="Nested flow depth limit exceeded")

        current_id = ancestor_parent_run_id


async def _load_run_definition_snapshot(
    db: AsyncSession,
    *,
    flow_id: UUID,
    flow_definition_version: int,
) -> dict[str, Any]:
    """Load the stored flow-definition snapshot for a specific run version."""
    version_result = await db.execute(
        select(FlowDefinitionVersion).where(
            FlowDefinitionVersion.flow_id == flow_id,
            FlowDefinitionVersion.version == flow_definition_version,
        )
    )
    version_record = version_result.scalar_one_or_none()
    if not version_record:
        raise HTTPException(
            status_code=404,
            detail=f"Version {flow_definition_version} not found for flow {flow_id}",
        )
    return version_record.definition_json


async def _prepare_run_request_payload(
    db: AsyncSession,
    *,
    contract: "CompiledInterfaceContract | None",
    related_targets: dict[str, list[UUID]],
    params: dict[str, Any],
    created_by: str | None,
    user_subject: str | None,
    user_roles: list[str] | None,
    run_id: UUID,
    flow_id: UUID,
    run_org_id: UUID,
    flow_definition_version: int | None = None,
    replay_query_targets: Mapping[str, tuple[dict[str, Any], list[UUID]]] | None = None,
    trigger_source: RunTriggerSource = RunTriggerSource.MANUAL,
    may_template_inputs: bool = False,
    check_device_rules: bool = True,
) -> tuple[
    dict[str, list[UUID]],
    dict[str, Any],
    dict[UUID, Device],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
]:
    """Normalize, validate, and resolve request inputs/targets for run creation.

    ``replay_query_targets`` (role -> (filters, device ids)) is what an existing
    child run's device queries resolved to; a replay with the same filters for
    a role reuses those ids instead of querying the inventory again.

    ``check_device_rules`` is false for that replay too: the child was admitted
    when it was created, so a device that changed since (now disabled, say)
    must not turn the parent's retry into an error instead of the same child.

    ``run_org_id`` is the consumer organization the run executes as. Device
    targets are constrained to that org plus the designated shared org, so an
    MSP's shared inventory is targetable from every tenant while a device from
    an unrelated org simply drops out of ``related_devices_map`` and is ignored
    (never an existence oracle). The shared org is resolved explicitly (not via
    the read-fallback ContextVar) so the boundary holds identically on
    interactive and server-derived (webhook/schedule/nested) run creation.

    The inputs of a flow with an interface are its fields. One the interface
    does not declare is refused on a manual run of a flow that declares any,
    so a typo surfaces, and dropped otherwise: the sender cannot fix it, or
    the flow takes no inputs at all. For the rules on
    templates in inputs (``trigger_source``, ``may_template_inputs``) see
    :mod:`apps.api.services.run_input_templates`.
    """
    target_queries: dict[str, tuple[str, dict[str, Any]]] = {}
    try:
        effective_related_targets, effective_params, default_target_roles = _split_target_fields(
            contract,
            related_targets,
            params,
            include_default_roles=True,
            target_queries=target_queries,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if contract is not None:
        undeclared = sorted(key for key in effective_params if key not in contract.fields)
        if undeclared and trigger_source is RunTriggerSource.MANUAL and contract.fields:
            raise HTTPException(
                status_code=400,
                detail=f"This flow has no inputs named: {', '.join(undeclared)}",
            )
        if undeclared:
            effective_params = {
                key: value for key, value in effective_params.items() if key in contract.fields
            }

    literal_inputs = trigger_source in LITERAL_INPUT_SOURCES
    # A schedule's templates were checked against whoever saved it. What no one
    # may submit is checked again here, at every firing.
    may_template = may_template_inputs or trigger_source is not RunTriggerSource.MANUAL
    if not literal_inputs:
        refuse_unpermitted_templates(effective_params, may_template=may_template)

    target_org_ids: list[UUID] = []
    if target_queries or any(effective_related_targets.values()):
        # Run targets may be the consumer org's own devices *or* the designated
        # shared org's devices (an MSP publishes shared inventory that every
        # tenant can act on). resolve_shared_org_id is consulted directly rather
        # than via org_read_filter's ContextVar so shared devices resolve on
        # every path — including server-derived runs (schedule/webhook/nested)
        # where shared_org_id is unset and the ORM net is inert, so this
        # explicit predicate is the tenant boundary. A target id outside these
        # orgs simply drops out of the map and is ignored (never an oracle).
        from .shared_org import resolve_shared_org_id

        target_org_ids = [run_org_id]
        shared_target_org_id = await resolve_shared_org_id(db, exclude_org_id=run_org_id)
        if shared_target_org_id is not None:
            target_org_ids.append(shared_target_org_id)

    # A device query becomes the devices it matches now, in the same orgs. One
    # that matches none, or more than the field allows, refuses the run -- but
    # only once its field turns out to be active (a hidden or disabled field's
    # role is dropped anyway), so the refusal waits for the conditions below.
    max_run_targets = int(get_settings().inventory_max_run_targets) if target_queries else 0
    query_failures: dict[str, str] = {}
    for role_name, (field_id, filters) in target_queries.items():
        replayed = (replay_query_targets or {}).get(role_name)
        if replayed is not None and replayed[0] == filters:
            effective_related_targets[role_name] = list(replayed[1])
            continue
        field = contract.fields[field_id] if contract is not None else None
        limit = query_limit(field, max_run_targets) if field is not None else max_run_targets
        try:
            effective_related_targets[role_name] = await resolve_target_query(
                db, filters, target_org_ids, limit=limit
            )
        except ValueError as exc:
            query_failures[role_name] = f"Target field '{field_id}': {exc}"
            effective_related_targets[role_name] = []

    all_related_device_ids = {
        device_id for device_ids in effective_related_targets.values() for device_id in device_ids
    }
    related_devices_map: dict[UUID, Device] = {}
    if all_related_device_ids:
        related_devices = (
            (
                await db.execute(
                    select(Device).where(
                        Device.id.in_(all_related_device_ids),
                        Device.org_id.in_(target_org_ids),
                        # A soft-deleted device is not a target. Without this a
                        # UUID kept targeting a deleted row while the
                        # provider-reference spelling (webhooks) refused it.
                        Device.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        related_devices_map = {device.id: device for device in related_devices}
        if contract is not None and default_target_roles:
            filtered_defaults = filter_available_target_field_related_targets(
                contract,
                {
                    role: effective_related_targets[role]
                    for role in default_target_roles
                    if role in effective_related_targets
                },
                set(related_devices_map),
            )
            effective_related_targets = {**effective_related_targets, **filtered_defaults}

    resolved_inputs: dict[str, Any] = {}
    submitted_inputs_json: dict[str, Any] = {}
    resolved_inputs_snapshot_json: dict[str, Any] = {}

    if contract is not None:
        ctx = RequestContext(
            user_subject=user_subject or created_by or "",
            user_roles=list(user_roles or []),
            db=db,
            flow_id=flow_id,
            flow_version=flow_definition_version,
            org_id=run_org_id,
        )
        target_selections = build_target_selections(contract, effective_related_targets)
        resolved_inputs, errors, warnings = await resolve_contract_inputs(
            contract,
            effective_params,
            ctx,
            get_registry(),
            target_selections=target_selections,
            literal=literal_inputs,
        )
        if not literal_inputs:
            # What the worker renders is the value after its field type read
            # it, so check that as well. A file the API looked up is data the
            # worker never renders (its name and metadata may hold "{{").
            file_keys = set(resolved_file_input_keys(_field_types(contract), resolved_inputs))
            refuse_unpermitted_templates(
                {
                    key: value
                    for key, value in resolved_inputs.items()
                    if effective_params.get(key) is not None and key not in file_keys
                },
                may_template=may_template,
            )
        errors.extend(
            validate_target_fields(
                contract,
                effective_params,
                target_selections,
                resolved_inputs,
            )
        )
        if query_failures:
            # Checked before the other errors, which would only repeat the
            # failure as a missing required target.
            active_failures = filter_active_related_targets(
                contract,
                {role: [] for role in query_failures},
                effective_params,
                target_selections,
                resolved_inputs,
            )
            if active_failures:
                raise HTTPException(
                    status_code=400,
                    detail="; ".join(query_failures[role] for role in active_failures),
                )
        errors.extend(
            await validate_target_field_membership(
                contract,
                effective_params,
                target_selections,
                resolved_inputs,
                ctx,
                get_registry(),
            )
        )
        if check_device_rules:
            errors.extend(
                await validate_target_field_rules(
                    contract,
                    effective_params,
                    target_selections,
                    resolved_inputs,
                    {str(device_id): device for device_id, device in related_devices_map.items()},
                    ctx,
                )
            )
        if errors:
            raise HTTPException(
                status_code=400,
                detail=f"Input validation errors: {', '.join(errors)}",
            )
        effective_related_targets = filter_active_related_targets(
            contract,
            effective_related_targets,
            effective_params,
            target_selections,
            resolved_inputs,
        )
        if target_queries:
            # Each query is capped on its own; the run as a whole is capped too.
            try:
                check_total_targets(effective_related_targets, max_run_targets)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        for warning in warnings:
            logger.warning(
                json.dumps(
                    {
                        "action": "run_input_warning",
                        "run_id": str(run_id),
                        "flow_id": str(flow_id),
                        "warning": warning,
                    }
                )
            )
        submitted_inputs_json = dict(effective_params)
        # A queried field keeps its query in the audit trail (the devices it
        # matched are the run's targets for its role).
        for field_id, filters in target_queries.values():
            submitted_inputs_json[field_id] = {QUERY_KEY: filters}
        resolved_inputs_snapshot_json = build_resolved_snapshot(contract, resolved_inputs)

    all_related_device_ids = {
        device_id for device_ids in effective_related_targets.values() for device_id in device_ids
    }
    if all_related_device_ids:
        missing_device_ids = sorted(
            str(device_id) for device_id in all_related_device_ids - set(related_devices_map)
        )
        if missing_device_ids:
            raise HTTPException(
                status_code=400,
                detail=(
                    "related_targets contains unknown device IDs: " + ", ".join(missing_device_ids)
                ),
            )

    return (
        effective_related_targets,
        effective_params,
        related_devices_map,
        resolved_inputs,
        submitted_inputs_json,
        resolved_inputs_snapshot_json,
    )


@overload
def _split_target_fields(
    contract: "CompiledInterfaceContract | None",
    related_targets: dict[str, list[UUID]],
    params: dict[str, Any],
    *,
    include_default_roles: Literal[False] = False,
    target_queries: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> tuple[dict[str, list[UUID]], dict[str, Any]]: ...


@overload
def _split_target_fields(
    contract: "CompiledInterfaceContract | None",
    related_targets: dict[str, list[UUID]],
    params: dict[str, Any],
    *,
    include_default_roles: Literal[True],
    target_queries: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> tuple[dict[str, list[UUID]], dict[str, Any], set[str]]: ...


def _split_target_fields(
    contract: "CompiledInterfaceContract | None",
    related_targets: dict[str, list[UUID]],
    params: dict[str, Any],
    *,
    include_default_roles: bool = False,
    target_queries: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> (
    tuple[dict[str, list[UUID]], dict[str, Any]]
    | tuple[dict[str, list[UUID]], dict[str, Any], set[str]]
):
    """Split device-target form fields out of params into related_targets.

    Device-target fields (``routes_to == "related_targets"``) submit device ids
    via the single form params payload. They must be routed to the targeting
    path (related_targets) and removed from inputs. Returns
    ``(effective_related_targets, effective_params)`` by default and includes
    a ``default_target_roles`` set when ``include_default_roles`` is true.

    A field that allows queries may carry ``{"query": {...}}`` instead of ids
    (submitted, or as its default). Its role is left out of the result and
    recorded in ``target_queries`` as ``role -> (field id, filters)`` for the
    caller to resolve; without ``target_queries`` a query is refused.
    """
    effective_related: dict[str, list[UUID]] = {
        role: list(ids) for role, ids in related_targets.items()
    }
    if contract is None:
        if include_default_roles:
            return effective_related, dict(params), set()
        return effective_related, dict(params)

    explicit_roles = {
        role
        for role, ids in related_targets.items()
        if any(device_id is not None for device_id in ids)
    }
    default_target_roles: set[str] = set()
    field_by_role: dict[str, str] = {}
    effective_params = dict(params)
    for field_id, field in contract.fields.items():
        if field.routes_to != "related_targets":
            continue
        role_name = (field.role or field_id).strip()
        # Two device fields mapping to the same role is ambiguous — reject it the
        # same way preview-resolve does, rather than silently keeping the first.
        if role_name in field_by_role:
            raise ValueError(
                f"Field '{field_id}': duplicate target role '{role_name}' already used by "
                f"field '{field_by_role[role_name]}'"
            )
        field_by_role[role_name] = field_id

        if field_id not in effective_params:
            if role_name not in explicit_roles and is_query_value(field.default_value):
                _record_target_query(
                    target_queries, field_id, field, role_name, field.default_value
                )
                continue
            if role_name not in explicit_roles and field.default_value is not None:
                try:
                    device_ids = coerce_device_ids(field.default_value)
                except ValueError as exc:
                    raise ValueError(f"Field '{field_id}': {exc}") from exc
                if device_ids:
                    effective_related[role_name] = device_ids
                    default_target_roles.add(role_name)
            continue
        raw_value = effective_params.pop(field_id)
        if role_name in explicit_roles:
            # Non-empty explicit related_targets win for API/webhook backward
            # compatibility; empty explicit roles are treated as absent so stale
            # UI/schedule artifacts cannot suppress the submitted form value.
            continue
        if is_query_value(raw_value):
            _record_target_query(target_queries, field_id, field, role_name, raw_value)
            continue
        try:
            device_ids = coerce_device_ids(raw_value)
        except ValueError as exc:
            raise ValueError(f"Field '{field_id}': {exc}") from exc
        if device_ids:
            effective_related[role_name] = device_ids
    if include_default_roles:
        return effective_related, effective_params, default_target_roles
    return effective_related, effective_params


def _target_queries_by_role(
    contract: "CompiledInterfaceContract | None", submitted_inputs: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """The device query each queried target role was resolved from (role -> filters)."""
    if contract is None:
        return {}
    queries: dict[str, dict[str, Any]] = {}
    for field_id, field in contract.fields.items():
        value = submitted_inputs.get(field_id)
        if field.routes_to == "related_targets" and is_query_value(value):
            queries[(field.role or field_id).strip()] = value[QUERY_KEY]
    return queries


def _stored_query_targets(
    run: RunModel, contract: "CompiledInterfaceContract | None"
) -> dict[str, tuple[dict[str, Any], list[UUID]]]:
    """What each device query of an existing run resolved to (role -> (filters, ids))."""
    stored_targets = run.related_targets_json or {}
    return {
        role: (filters, [UUID(str(device_id)) for device_id in stored_targets.get(role, [])])
        for role, filters in _target_queries_by_role(
            contract, run.submitted_inputs_json or {}
        ).items()
    }


def _record_target_query(
    target_queries: dict[str, tuple[str, dict[str, Any]]] | None,
    field_id: str,
    field: "CompiledField",
    role_name: str,
    raw_value: Any,
) -> None:
    """Validate a device query of ``field`` and record it for its role (``ValueError``)."""
    if target_queries is None or not field_allows_query(field):
        raise ValueError(f"Field '{field_id}': this device field takes device ids, not a query")
    try:
        target_queries[role_name] = (field_id, parse_target_query(raw_value))
    except ValueError as exc:
        raise ValueError(f"Field '{field_id}': {exc}") from exc


def _field_types(contract: "CompiledInterfaceContract | None") -> dict[str, str]:
    """Each run-form field's type by field id (none without a form)."""
    if contract is None:
        return {}
    return {field_id: field.type for field_id, field in contract.fields.items()}


def _load_flow_contract(
    definition_to_execute: dict[str, Any],
    *,
    flow_id: UUID | None = None,
) -> "CompiledInterfaceContract | None":
    """Compile the interface contract for the definition being executed.

    The interface graph is versioned inside ``definition_json``, so pinned
    versions compile their own snapshot. Raises 400 when the graph is invalid
    or has compile errors — a run must never silently ignore the authored form.
    """
    graph_data = definition_to_execute.get("form")
    if graph_data is not None:
        if not isinstance(graph_data, dict):
            raise HTTPException(
                status_code=400,
                detail="Flow interface graph is invalid: expected an object",
            )
        try:
            graph = InterfaceGraph.model_validate(graph_data)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Flow interface graph is invalid: {exc}",
            ) from exc
        contract, problems = compile_interface_graph(graph, get_registry())
        errors = [p.message for p in problems if p.severity == InterfaceProblemSeverity.ERROR]
        if errors:
            raise HTTPException(
                status_code=400,
                detail="Flow interface has compile errors: " + "; ".join(errors),
            )
        return contract

    return None
