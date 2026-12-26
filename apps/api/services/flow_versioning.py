# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers for flow draft/commit versioning state."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    FlowAttachment as FlowAttachmentModel,
    FlowAttachmentVersion as FlowAttachmentVersionModel,
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
)

AttachmentHashInputs = list[tuple[str, str]]


@dataclass(frozen=True)
class PersistedDraftState:
    """Stable persisted draft/commit comparison result for a flow."""

    draft_hash: str
    committed_hash: str | None
    is_dirty: bool


def _without_unset_transports(definition_json: dict[str, Any]) -> dict[str, Any]:
    """``definition_json`` without the ``transport`` keys that are null.

    Flows stored before 1.1 have no such key on their nodes, and a save since
    writes null. Both mean the same, so saving an old flow as it is must not
    turn it into an uncommitted draft.
    """
    graph = definition_json.get("graph")
    if not isinstance(graph, dict):
        return definition_json
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return definition_json
    kept = [
        {key: value for key, value in node.items() if key != "transport" or value is not None}
        if isinstance(node, dict)
        else node
        for node in nodes
    ]
    return {**definition_json, "graph": {**graph, "nodes": kept}}


def compute_flow_state_hash(
    definition_json: dict[str, Any],
    attachments: Sequence[tuple[str, str]],
) -> str:
    """Compute a stable hash for a flow definition plus its attachment set."""
    serialized = json.dumps(
        {
            "definition": _without_unset_transports(definition_json),
            "attachments": [
                {"filename": filename, "content_hash": content_hash}
                for filename, content_hash in sorted(attachments, key=lambda item: item[0])
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode()).hexdigest()[:32]


def determine_persisted_draft_dirty(
    *,
    committed_version: int | None,
    draft_hash: str,
    committed_hash: str | None,
) -> bool:
    """Return whether the saved draft differs from the last committed state."""
    if committed_version is None:
        return True
    if committed_hash is None:
        return True
    return draft_hash != committed_hash


def build_persisted_draft_state(
    *,
    committed_version: int | None,
    draft_definition_json: dict[str, Any],
    draft_attachments: Sequence[tuple[str, str]],
    committed_definition_json: dict[str, Any] | None = None,
    committed_attachments: Sequence[tuple[str, str]] | None = None,
) -> PersistedDraftState:
    """Build canonical persisted draft state for a flow."""
    draft_hash = compute_flow_state_hash(draft_definition_json, draft_attachments)
    committed_hash = None
    if committed_definition_json is not None:
        committed_hash = compute_flow_state_hash(
            committed_definition_json,
            committed_attachments or [],
        )

    return PersistedDraftState(
        draft_hash=draft_hash,
        committed_hash=committed_hash,
        is_dirty=determine_persisted_draft_dirty(
            committed_version=committed_version,
            draft_hash=draft_hash,
            committed_hash=committed_hash,
        ),
    )


async def load_draft_attachment_hash_inputs_by_flow(
    db: AsyncSession,
    *,
    flow_ids: Iterable[UUID],
) -> dict[UUID, AttachmentHashInputs]:
    """Load current draft attachment fingerprints grouped by flow ID."""
    flow_id_list = list(flow_ids)
    if not flow_id_list:
        return {}

    result = await db.execute(
        select(
            FlowAttachmentModel.flow_id,
            FlowAttachmentModel.filename,
            FlowAttachmentModel.content_hash,
        )
        .where(FlowAttachmentModel.flow_id.in_(flow_id_list))
        .order_by(FlowAttachmentModel.flow_id.asc(), FlowAttachmentModel.filename.asc())
    )

    grouped: defaultdict[UUID, AttachmentHashInputs] = defaultdict(list)
    for flow_id, filename, content_hash in result.all():
        grouped[flow_id].append((filename, content_hash))
    return dict(grouped)


async def load_version_attachment_hash_inputs_by_version(
    db: AsyncSession,
    *,
    flow_version_ids: Iterable[UUID],
) -> dict[UUID, AttachmentHashInputs]:
    """Load committed attachment fingerprints grouped by flow version ID."""
    flow_version_id_list = list(flow_version_ids)
    if not flow_version_id_list:
        return {}

    result = await db.execute(
        select(
            FlowAttachmentVersionModel.flow_definition_version_id,
            FlowAttachmentVersionModel.filename,
            FlowAttachmentVersionModel.content_hash,
        )
        .where(FlowAttachmentVersionModel.flow_definition_version_id.in_(flow_version_id_list))
        .order_by(
            FlowAttachmentVersionModel.flow_definition_version_id.asc(),
            FlowAttachmentVersionModel.filename.asc(),
        )
    )

    grouped: defaultdict[UUID, AttachmentHashInputs] = defaultdict(list)
    for flow_version_id, filename, content_hash in result.all():
        grouped[flow_version_id].append((filename, content_hash))
    return dict(grouped)


async def load_committed_flow_version(
    db: AsyncSession,
    flow: FlowDefinitionModel,
) -> FlowDefinitionVersionModel | None:
    """Load the version row currently pointed to by ``flow.committed_version``."""
    if flow.committed_version is None:
        return None
    return (
        await db.execute(
            select(FlowDefinitionVersionModel).where(
                FlowDefinitionVersionModel.flow_id == flow.id,
                FlowDefinitionVersionModel.version == flow.committed_version,
            )
        )
    ).scalar_one_or_none()


async def flow_draft_needs_commit(db: AsyncSession, flow: FlowDefinitionModel) -> bool:
    """Return whether a flow's current draft has no matching committed snapshot."""
    committed = await load_committed_flow_version(db, flow)
    if committed is None:
        return True

    draft_attachments = await load_draft_attachment_hash_inputs_by_flow(
        db,
        flow_ids=[flow.id],
    )
    committed_attachments = await load_version_attachment_hash_inputs_by_version(
        db,
        flow_version_ids=[committed.id],
    )
    persisted_state = build_persisted_draft_state(
        committed_version=flow.committed_version,
        draft_definition_json=flow.definition_json or {},
        draft_attachments=draft_attachments.get(flow.id, []),
        committed_definition_json=committed.definition_json or {},
        committed_attachments=committed_attachments.get(committed.id, []),
    )
    return persisted_state.is_dirty


async def draft_attachment_changes(db: AsyncSession, flow: FlowDefinitionModel) -> list[str]:
    """Filenames whose draft attachment differs from the committed version.

    Added, removed and edited files all count; with no committed version yet,
    every draft attachment does.
    """
    draft = dict(
        (await load_draft_attachment_hash_inputs_by_flow(db, flow_ids=[flow.id])).get(flow.id, [])
    )
    committed_version = await load_committed_flow_version(db, flow)
    committed: dict[str, str] = {}
    if committed_version is not None:
        committed = dict(
            (
                await load_version_attachment_hash_inputs_by_version(
                    db, flow_version_ids=[committed_version.id]
                )
            ).get(committed_version.id, [])
        )
    return sorted(
        name for name in draft.keys() | committed.keys() if draft.get(name) != committed.get(name)
    )


async def host_access_attachment_publication_steps(
    db: AsyncSession, flow: FlowDefinitionModel
) -> list[str]:
    """Host-access steps whose mounted attachments the draft changes, per the committed version.

    Publishing such a draft takes admin authority (see
    :func:`~apps.api.services.egress_admission.host_access_attachment_steps`):
    a commit by anyone else, and every automatic commit made for someone who
    is not an admin, leaves the draft unpublished. Empty when nothing needs it.
    """
    # Lazy import: egress_admission imports the API schemas.
    from .egress_admission import host_access_attachment_steps

    definition = flow.definition_json if isinstance(flow.definition_json, dict) else None
    if not definition:
        return []
    return host_access_attachment_steps(definition, await draft_attachment_changes(db, flow))


async def commit_flow_draft_snapshot(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    *,
    message: str | None = None,
    created_by: str | None = None,
) -> FlowDefinitionVersionModel:
    """Create an immutable committed snapshot for a flow draft.

    The helper does not commit the database transaction; callers keep their
    existing transaction boundary. It mirrors the API commit endpoint's version
    snapshot behavior so non-UI import paths produce runnable flows too.
    """
    target_version = max(
        int(flow.version or 0),
        int(flow.committed_version or 0) + 1,
        1,
    )
    latest_existing = (
        await db.execute(
            select(FlowDefinitionVersionModel)
            .where(FlowDefinitionVersionModel.flow_id == flow.id)
            .order_by(FlowDefinitionVersionModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_existing is not None and latest_existing.version >= target_version:
        target_version = latest_existing.version + 1

    now = datetime.now(UTC)
    draft_attachments = (
        (
            await db.execute(
                select(FlowAttachmentModel).where(FlowAttachmentModel.flow_id == flow.id)
            )
        )
        .scalars()
        .all()
    )

    version_record = FlowDefinitionVersionModel(
        id=uuid4(),
        flow_id=flow.id,
        version=target_version,
        definition_json=flow.definition_json or {},
        schema_version=2,
        message=message or f"Version {target_version}",
        created_at=now,
        created_by=created_by,
    )
    db.add(version_record)
    await db.flush()

    for attachment in draft_attachments:
        db.add(
            FlowAttachmentVersionModel(
                id=uuid4(),
                flow_definition_version_id=version_record.id,
                flow_id=flow.id,
                version=target_version,
                flow_attachment_id=attachment.id,
                filename=attachment.filename,
                content=attachment.content,
                content_hash=attachment.content_hash,
                size_bytes=attachment.size_bytes,
                created_at=now,
                created_by=created_by,
            )
        )

    flow.committed_version = target_version
    return version_record
