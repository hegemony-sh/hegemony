# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow versioning endpoints for draft/commit workflow."""

import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType
from packages.core.flow_definition import graph_size_error, normalize_form_key

from ..audit import emit_audit_log, entity_to_dict
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import (
    FlowAttachment as FlowAttachmentModel,
    FlowAttachmentVersion as FlowAttachmentVersionModel,
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
)
from ..schemas import AUTH_ERROR_RESPONSES, graph_annotation_errors
from ..services.flow_serializer import definition_diff_details
from ..services.flow_versioning import (
    build_persisted_draft_state,
    load_draft_attachment_hash_inputs_by_flow,
    load_version_attachment_hash_inputs_by_version,
)
from ..tenancy_orm import org_filter, org_read_filter
from .flows import (
    _ensure_known_step_handlers,
    _ensure_no_env_file_refs,
    _ensure_run_container_egress_authorized,
    _ensure_run_container_host_access_authorized,
    _ensure_run_container_uses_params_only,
)
from .flows.lifecycle import FLOW_AUDIT_DIGEST_FIELDS, FLOW_AUDIT_SNAPSHOT_FIELDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/flows", tags=["flow-versions"])


def _flow_snapshot(flow: FlowDefinitionModel) -> dict[str, Any]:
    return entity_to_dict(flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS)


async def _audit_draft_change(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    principal: CurrentPrincipal,
    *,
    action: AuditAction,
    before: dict[str, Any],
    before_definition: dict | None,
    operation: str,
    **extra: Any,
) -> None:
    """Record a draft change as an update on the flow, with the diff of what changed.

    The snapshots digest the definition, which says only that it changed;
    ``before_definition`` is the definition as it stood, so the entry can carry
    a unified diff of the canonical YAML alongside it.
    """
    await emit_audit_log(
        db,
        "entity.updated",
        action,
        AuditOutcome.SUCCESS,
        AuditResourceType.FLOW,
        before_state=before,
        after_state=_flow_snapshot(flow),
        extra_details={
            "operation": operation,
            **definition_diff_details(before_definition, flow.definition_json),
            **extra,
        },
        entity=flow,
        actor=principal,
    )


async def _get_flow_in_org(
    db: AsyncSession, flow_id: UUID, org, *, include_deleted: bool = False, readable: bool = False
) -> FlowDefinitionModel | None:
    """Fetch a flow by id within the active org (db.get bypasses the scoping net).

    Soft-deleted flows are excluded unless ``include_deleted`` — draft
    mutations must never target a trashed flow, while version-history reads
    still resolve one. ``readable`` additionally admits the designated shared
    org's flows (version-history READS only; draft mutations stay strict).
    Mirrors ``flows/_shared.py::get_flow_in_org``.
    """
    criterion = (
        org_read_filter(FlowDefinitionModel, org)
        if readable
        else org_filter(FlowDefinitionModel, org)
    )
    result = await db.execute(
        select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id, criterion)
    )
    flow = result.scalar_one_or_none()
    if flow is None:
        return None
    if not include_deleted and flow.deleted_at is not None:
        return None
    return flow


async def _restore_draft_attachments_from_version(
    db: AsyncSession,
    *,
    flow_id: UUID,
    version_record: FlowDefinitionVersionModel,
) -> None:
    """Replace draft attachments with the attachment set from a committed version."""
    current_result = await db.execute(
        select(FlowAttachmentModel).where(FlowAttachmentModel.flow_id == flow_id)
    )
    for attachment in current_result.scalars().all():
        await db.delete(attachment)

    version_attachments_result = await db.execute(
        select(FlowAttachmentVersionModel)
        .where(FlowAttachmentVersionModel.flow_definition_version_id == version_record.id)
        .order_by(FlowAttachmentVersionModel.filename.asc())
    )
    for attachment in version_attachments_result.scalars().all():
        db.add(
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=flow_id,
                filename=attachment.filename,
                content=attachment.content,
                content_hash=attachment.content_hash,
                size_bytes=attachment.size_bytes,
                created_by=attachment.created_by,
            )
        )


# =============================================================================
# Request/Response Schemas
# =============================================================================


class FlowVersionSummary(BaseModel):
    """Summary of a flow version for list display."""

    version: int
    message: str | None = None
    created_at: datetime
    created_by: str | None = None


class FlowVersionDetail(BaseModel):
    """Full details of a flow version."""

    version: int
    definition_json: dict
    schema_version: int
    message: str | None = None
    created_at: datetime
    created_by: str | None = None


class FlowVersionComparison(BaseModel):
    """Comparison between two flow versions."""

    from_version: int
    to_version: int
    from_definition: dict
    to_definition: dict
    # Summary of differences
    added_nodes: list[str] = []  # Node IDs added in to_version
    removed_nodes: list[str] = []  # Node IDs removed from from_version
    modified_nodes: list[str] = []  # Node IDs present in both but changed
    # Edges have no ids; entries are human-readable references in the form
    # "source:outcome->target" (plus " (termination)" for termination edges).
    added_edges: list[str] = []  # Edge references added
    removed_edges: list[str] = []  # Edge references removed


# NOTE: Commit request/response schemas are in schemas.py (used by flows.py commit endpoint)


class DraftRequest(BaseModel):
    """Request to save draft without committing."""

    definition_json: dict
    schema_version: int = Field(
        default=2,
        ge=1,
        le=2,
        description="Schema version of the definition (must be 1 or 2)",
    )

    @field_validator("definition_json")
    @classmethod
    def _normalize_form_key(cls, value: dict) -> dict:
        """Keep drafts from older editors in the same shape as migrated rows."""
        return normalize_form_key(value)


class DraftResponse(BaseModel):
    """Response after saving draft."""

    draft_saved_at: datetime


class RestoreResponse(BaseModel):
    """Response after restoring a version to draft."""

    restored_version: int
    draft_updated_at: datetime


class FlowVersioningInfo(BaseModel):
    """Versioning metadata for a flow."""

    committed_version: int | None
    draft_hash: str | None
    committed_hash: str | None
    draft_updated_at: datetime | None
    is_dirty: bool


# =============================================================================
# Endpoints
# =============================================================================


@router.get(
    "/{flow_id}/versions",
    response_model=list[FlowVersionSummary],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_versions(
    flow_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FlowVersionSummary]:
    """List all committed versions of a flow."""
    # Check flow exists in the active org
    flow = await _get_flow_in_org(db, flow_id, org, include_deleted=True, readable=True)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Get all versions ordered by version desc
    result = await db.execute(
        select(FlowDefinitionVersionModel)
        .where(FlowDefinitionVersionModel.flow_id == flow_id)
        .order_by(FlowDefinitionVersionModel.version.desc())
    )
    versions = result.scalars().all()

    return [
        FlowVersionSummary(
            version=v.version,
            message=v.message,
            created_at=v.created_at,
            created_by=v.created_by,
        )
        for v in versions
    ]


def _edge_identity(edge: dict) -> tuple[str, str, str, str]:
    """Identity quadruple of an edge — edges carry no ids."""
    return (
        str(edge.get("source") or ""),
        str(edge.get("source_outcome") or ""),
        str(edge.get("target") or ""),
        str(edge.get("edge_type") or edge.get("type") or "execution"),
    )


def _edge_identity_display(key: tuple[str, str, str, str]) -> str:
    """Human-readable form of an edge identity for comparison summaries."""
    source, outcome, target, edge_type = key
    ref = f"{source}:{outcome}->{target}"
    return f"{ref} (termination)" if edge_type == "termination" else ref


@router.get(
    "/{flow_id}/versions/compare",
    response_model=FlowVersionComparison,
    responses=AUTH_ERROR_RESPONSES,
)
async def compare_versions(
    flow_id: UUID,
    from_version: int,
    to_version: int,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowVersionComparison:
    """Compare two versions of a flow.

    Returns the definitions and a summary of differences (added/removed/modified nodes).
    """
    if await _get_flow_in_org(db, flow_id, org, include_deleted=True, readable=True) is None:
        raise HTTPException(status_code=404, detail="Flow not found")
    # Get from_version
    result = await db.execute(
        select(FlowDefinitionVersionModel).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == from_version,
        )
    )
    from_v = result.scalar_one_or_none()
    if not from_v:
        raise HTTPException(status_code=404, detail=f"Version {from_version} not found")

    # Get to_version
    result = await db.execute(
        select(FlowDefinitionVersionModel).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == to_version,
        )
    )
    to_v = result.scalar_one_or_none()
    if not to_v:
        raise HTTPException(status_code=404, detail=f"Version {to_version} not found")

    # Compute differences
    from_graph = from_v.definition_json.get("graph", {})
    to_graph = to_v.definition_json.get("graph", {})

    from_nodes = {n.get("id"): n for n in from_graph.get("nodes", [])}
    to_nodes = {n.get("id"): n for n in to_graph.get("nodes", [])}

    # Edges have no ids: key them by their identity quadruple. Older version
    # snapshots may still carry a legacy "id" field — it is ignored here.
    from_edge_keys = {_edge_identity(e) for e in from_graph.get("edges", [])}
    to_edge_keys = {_edge_identity(e) for e in to_graph.get("edges", [])}

    # Compute node differences
    from_node_ids = set(from_nodes.keys())
    to_node_ids = set(to_nodes.keys())

    added_nodes = list(to_node_ids - from_node_ids)
    removed_nodes = list(from_node_ids - to_node_ids)
    common_nodes = from_node_ids & to_node_ids

    # Check for modified nodes (same ID but different content)
    modified_nodes = []
    for node_id in common_nodes:
        if from_nodes[node_id] != to_nodes[node_id]:
            modified_nodes.append(node_id)

    # Compute edge differences
    added_edges = sorted(_edge_identity_display(k) for k in to_edge_keys - from_edge_keys)
    removed_edges = sorted(_edge_identity_display(k) for k in from_edge_keys - to_edge_keys)

    return FlowVersionComparison(
        from_version=from_version,
        to_version=to_version,
        from_definition=from_v.definition_json,
        to_definition=to_v.definition_json,
        added_nodes=added_nodes,
        removed_nodes=removed_nodes,
        modified_nodes=modified_nodes,
        added_edges=added_edges,
        removed_edges=removed_edges,
    )


@router.get(
    "/{flow_id}/versions/{version}",
    response_model=FlowVersionDetail,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_version(
    flow_id: UUID,
    version: int,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowVersionDetail:
    """Get a specific version of a flow."""
    if await _get_flow_in_org(db, flow_id, org, include_deleted=True, readable=True) is None:
        raise HTTPException(status_code=404, detail="Flow not found")
    result = await db.execute(
        select(FlowDefinitionVersionModel).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == version,
        )
    )
    v = result.scalar_one_or_none()
    if not v:
        raise HTTPException(status_code=404, detail="Version not found")

    return FlowVersionDetail(
        version=v.version,
        definition_json=v.definition_json,
        schema_version=v.schema_version,
        message=v.message,
        created_at=v.created_at,
        created_by=v.created_by,
    )


# NOTE: Commit endpoint is in flows.py to avoid duplication


@router.post(
    "/{flow_id}/draft",
    response_model=DraftResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def save_draft(
    flow_id: UUID,
    request: DraftRequest,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> DraftResponse:
    """Save draft without committing.

    ``definition_json`` arrives as free-form JSON straight from the caller, so
    this endpoint is an authoring path exactly like ``PUT /flows/{id}`` and
    carries the same egress admission. Without it, a non-admin could widen a
    step's egress here and reach the firewall through the commit path — commit
    re-reads the stored row rather than re-authorizing it.
    """
    flow = await _get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    before_state = _flow_snapshot(flow)
    before_definition = flow.definition_json

    _ensure_known_step_handlers(request.definition_json)
    _ensure_run_container_uses_params_only(request.definition_json)
    _ensure_no_env_file_refs(request.definition_json)
    _ensure_run_container_host_access_authorized(request.definition_json, principal)
    _ensure_run_container_egress_authorized(request.definition_json, principal)
    # The draft is free-form JSON, so check its canvas notes here: every
    # canvas renders them, and a malformed list would break them all.
    note_errors = graph_annotation_errors(request.definition_json.get("graph"))
    if note_errors:
        raise HTTPException(status_code=422, detail="; ".join(note_errors))
    size_error = graph_size_error(request.definition_json.get("graph"))
    if size_error:
        raise HTTPException(status_code=422, detail=size_error)

    flow.definition_json = request.definition_json
    flow.schema_version = request.schema_version
    flow.draft_updated_at = datetime.now(UTC).replace(tzinfo=None)
    await _audit_draft_change(
        db,
        flow,
        principal,
        action=AuditAction.UPDATE,
        before=before_state,
        before_definition=before_definition,
        operation="save_draft",
        schema_version=request.schema_version,
    )

    await db.commit()
    await db.refresh(flow)

    logger.info(
        json.dumps(
            {
                "action": "save_draft",
                "flow_id": str(flow_id),
                "schema_version": request.schema_version,
            }
        )
    )

    assert flow.draft_updated_at is not None, "Draft timestamp missing after save"
    return DraftResponse(draft_saved_at=flow.draft_updated_at)


@router.post(
    "/{flow_id}/restore/{version}",
    response_model=RestoreResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_version(
    flow_id: UUID,
    version: int,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> RestoreResponse:
    """Restore a specific version to draft (does not change committed version).

    Admission applies even though the content is stored rather than supplied:
    a version can carry a policy this caller could not have authored — an admin
    widened it, or it arrived through an import path — and restoring makes it
    this caller's draft, one commit away from the firewall. The cost is that a
    non-admin cannot pull back an admin-widened version; that is the safe
    direction to fail.
    """
    flow = await _get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    before_state = _flow_snapshot(flow)
    before_definition = flow.definition_json

    # Get the version to restore
    result = await db.execute(
        select(FlowDefinitionVersionModel).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == version,
        )
    )
    v = result.scalar_one_or_none()
    if not v:
        raise HTTPException(status_code=404, detail="Version not found")

    # As for a draft save: an older version may name a handler this API no
    # longer has, whose container options admission cannot check. (A revert
    # is not refused: the committed version it copies is what runs anyway.)
    _ensure_known_step_handlers(v.definition_json or {})
    _ensure_run_container_uses_params_only(v.definition_json or {})
    _ensure_run_container_host_access_authorized(v.definition_json or {}, principal)
    _ensure_run_container_egress_authorized(v.definition_json or {}, principal)

    # Load version into draft
    flow.definition_json = v.definition_json
    flow.schema_version = v.schema_version
    flow.draft_updated_at = datetime.now(UTC).replace(tzinfo=None)
    await _restore_draft_attachments_from_version(db, flow_id=flow_id, version_record=v)
    await _audit_draft_change(
        db,
        flow,
        principal,
        action=AuditAction.RESTORE,
        before=before_state,
        before_definition=before_definition,
        operation="restore_version",
        from_version=version,
    )

    await db.commit()
    await db.refresh(flow)

    assert flow.draft_updated_at is not None, "Draft timestamp missing after restore"
    logger.info(
        json.dumps(
            {
                "action": "restore_version",
                "flow_id": str(flow_id),
                "restored_version": version,
            }
        )
    )

    return RestoreResponse(
        restored_version=version,
        draft_updated_at=flow.draft_updated_at,
    )


@router.post(
    "/{flow_id}/revert-draft",
    response_model=RestoreResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def revert_draft(
    flow_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> RestoreResponse:
    """Revert draft to the current committed version.

    Admitted for the same reason as :func:`restore_version` — the committed
    version is stored content that this caller may not have been able to
    author.
    """
    flow = await _get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    before_state = _flow_snapshot(flow)
    before_definition = flow.definition_json

    if not flow.committed_version:
        raise HTTPException(status_code=400, detail="No committed version to revert to")

    # Get the committed version
    result = await db.execute(
        select(FlowDefinitionVersionModel).where(
            FlowDefinitionVersionModel.flow_id == flow_id,
            FlowDefinitionVersionModel.version == flow.committed_version,
        )
    )
    v = result.scalar_one_or_none()
    if not v:
        raise HTTPException(status_code=500, detail="Committed version not found")

    _ensure_run_container_uses_params_only(v.definition_json or {})
    _ensure_run_container_host_access_authorized(v.definition_json or {}, principal)
    _ensure_run_container_egress_authorized(v.definition_json or {}, principal)

    # Revert draft to committed
    flow.definition_json = v.definition_json
    flow.schema_version = v.schema_version  # Keep schema_version in sync
    flow.draft_updated_at = datetime.now(UTC).replace(tzinfo=None)
    await _restore_draft_attachments_from_version(db, flow_id=flow_id, version_record=v)
    await _audit_draft_change(
        db,
        flow,
        principal,
        action=AuditAction.RESTORE,
        before=before_state,
        before_definition=before_definition,
        operation="revert_draft",
        to_version=flow.committed_version,
    )

    await db.commit()
    await db.refresh(flow)

    assert flow.draft_updated_at is not None, "Draft timestamp missing after revert"
    logger.info(
        json.dumps(
            {
                "action": "revert_draft",
                "flow_id": str(flow_id),
                "reverted_to_version": flow.committed_version,
            }
        )
    )

    return RestoreResponse(
        restored_version=flow.committed_version,
        draft_updated_at=flow.draft_updated_at,
    )


@router.get(
    "/{flow_id}/versioning-info",
    response_model=FlowVersioningInfo,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_versioning_info(
    flow_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowVersioningInfo:
    """Get versioning metadata for a flow (draft/committed status)."""
    flow = await _get_flow_in_org(db, flow_id, org, include_deleted=True, readable=True)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    draft_attachment_inputs = await load_draft_attachment_hash_inputs_by_flow(
        db,
        flow_ids=[flow_id],
    )
    committed_definition_json = None
    committed_attachment_inputs: list[tuple[str, str]] = []

    if flow.committed_version:
        result = await db.execute(
            select(FlowDefinitionVersionModel).where(
                FlowDefinitionVersionModel.flow_id == flow_id,
                FlowDefinitionVersionModel.version == flow.committed_version,
            )
        )
        v = result.scalar_one_or_none()
        if v is None:
            logger.warning(
                json.dumps(
                    {
                        "action": "get_versioning_info",
                        "error": "committed_version_not_found",
                        "flow_id": str(flow_id),
                        "committed_version": flow.committed_version,
                    }
                )
            )
            raise HTTPException(
                status_code=500,
                detail=f"Committed version {flow.committed_version} not found in database",
            )
        committed_definition_json = v.definition_json
        committed_attachment_inputs = (
            await load_version_attachment_hash_inputs_by_version(
                db,
                flow_version_ids=[v.id],
            )
        ).get(v.id, [])

    persisted_state = build_persisted_draft_state(
        committed_version=flow.committed_version,
        draft_definition_json=flow.definition_json,
        draft_attachments=draft_attachment_inputs.get(flow_id, []),
        committed_definition_json=committed_definition_json,
        committed_attachments=committed_attachment_inputs,
    )

    return FlowVersioningInfo(
        committed_version=flow.committed_version,
        draft_hash=persisted_state.draft_hash,
        committed_hash=persisted_state.committed_hash,
        draft_updated_at=flow.draft_updated_at,
        is_dirty=persisted_state.is_dirty,
    )
