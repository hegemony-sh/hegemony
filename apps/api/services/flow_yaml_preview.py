# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Build a YAML preview for a single flow.

Produces the same format as the settings YAML export but scoped to a single
flow: its serialized definition, notification subscriptions, and inline
file attachments.

The preview shows the draft by default. Given a committed version, it shows
what that commit froze -- the definition and the attachment contents -- so the
editor can compare the two texts and show what a commit would change.
"""

from __future__ import annotations

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core.enums import NotificationEvent

from ..models import (
    FlowAttachment as FlowAttachmentModel,
    FlowAttachmentVersion as FlowAttachmentVersionModel,
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
    FlowNotificationSubscription as FlowNotificationSubscriptionModel,
    GitRepository as GitRepositoryModel,
)
from ..schemas_config_exchange import (
    CURRENT_SCHEMA_VERSION,
    FlowAttachmentBundle,
    FlowBundle,
    FlowNotificationSubscriptionBundle,
)
from ..tenancy_orm import org_filter
from .flow_serializer import FLOW_DEFAULTS, IndentedDumper, serialize_flow_definition
from .sync._shared.yaml_safe import YAML_NO_WRAP

# ── Public API ────────────────────────────────────────────────


async def build_flow_yaml_preview(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    *,
    version: FlowDefinitionVersionModel | None = None,
    definition: dict | None = None,
) -> str:
    """Return a YAML string representing the export bundle for *flow*.

    With *version*, the definition and the attachment contents come from that
    committed version instead of the draft. Everything a commit does not
    freeze (name, description, tags, git link, notification subscriptions)
    stays as it is now, so a comparison with the draft preview shows exactly
    the changes a commit would publish and nothing else.

    *definition*, when given, is used instead of the stored one (the draft's,
    or *version*'s): the caller's normalized copy of it.
    """

    # ── Git repo name lookup ──
    git_repo_name: str | None = None
    if flow.git_repo_id:
        # Constrain to the flow's own org (the session net already scopes
        # GitRepository, but keep the filter explicit per the tenancy convention).
        repo = (
            await db.execute(
                select(GitRepositoryModel).where(
                    GitRepositoryModel.id == flow.git_repo_id,
                    org_filter(GitRepositoryModel, flow.org_id),
                )
            )
        ).scalar_one_or_none()
        if repo:
            git_repo_name = repo.name

    # ── Serialise definition ──
    if definition is not None:
        source_definition = definition
    else:
        source_definition = version.definition_json if version is not None else flow.definition_json
    definition = dict(source_definition) if source_definition else {}
    definition = serialize_flow_definition(
        definition,
        flow_name=flow.name,
        flow_description=flow.description,
    )
    # Devices and files are named the way every export names them, not by id.
    from .sync.serialization.adapters.flow import export_references

    definition = await export_references(db, definition)

    flow_bundle = FlowBundle(
        name=flow.name,
        description=flow.description,
        tags=dict(flow.tags) if flow.tags else None,
        pinned=True if flow.pinned else None,
        definition=definition,
        git_repository=git_repo_name if flow.git_repo_id and git_repo_name else None,
        git_path=flow.git_path if flow.git_repo_id and git_repo_name else None,
        git_branch=flow.git_branch if flow.git_repo_id and git_repo_name else None,
        sync_mode=flow.sync_mode if flow.git_repo_id and git_repo_name else None,
        auto_commit=flow.auto_commit if flow.git_repo_id and git_repo_name else None,
    )

    # ── Notification subscriptions ──
    subs_result = await db.execute(
        select(FlowNotificationSubscriptionModel)
        .where(FlowNotificationSubscriptionModel.flow_id == flow.id)
        .options(selectinload(FlowNotificationSubscriptionModel.destination))
        .order_by(FlowNotificationSubscriptionModel.created_at)
    )
    subs = subs_result.scalars().all()

    dest_name_by_id: dict = {}
    for s in subs:
        if s.destination:
            dest_name_by_id[s.destination_id] = s.destination.name

    subscription_bundles = sorted(
        [
            FlowNotificationSubscriptionBundle(
                flow=flow.name,
                destination=dest_name_by_id.get(s.destination_id, ""),
                event=NotificationEvent(s.event),
                enabled=s.enabled,
                filters_json=s.filters_json if s.filters_json else None,
            )
            for s in subs
            if s.destination_id in dest_name_by_id
        ],
        key=lambda b: (b.destination, str(b.event)),
    )

    # ── File attachments (inline content) ──
    attachments_result = await db.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == flow.id)
        .order_by(FlowAttachmentModel.filename)
    )
    attachments = attachments_result.scalars().all()

    def _attachment_git_repository(attachment: FlowAttachmentModel | None) -> str | None:
        if attachment is None or not git_repo_name:
            return None
        if attachment.git_repo_id and attachment.git_repo_id == flow.git_repo_id:
            return git_repo_name
        return None

    if version is None:
        attachment_bundles = [
            FlowAttachmentBundle(
                flow=flow.name,
                filename=a.filename,
                content=a.content,
                git_repository=_attachment_git_repository(a),
                git_file_path=a.git_file_path,
            )
            for a in attachments
        ]
    else:
        # A committed attachment keeps its content but not its git link, which
        # is not versioned. Borrow the link from the draft file of the same
        # name so an unchanged file reads the same in both previews.
        draft_by_filename = {a.filename: a for a in attachments}
        version_attachments = (
            (
                await db.execute(
                    select(FlowAttachmentVersionModel)
                    .where(FlowAttachmentVersionModel.flow_definition_version_id == version.id)
                    .order_by(FlowAttachmentVersionModel.filename)
                )
            )
            .scalars()
            .all()
        )
        attachment_bundles = []
        for snapshot in version_attachments:
            draft_attachment = draft_by_filename.get(snapshot.filename)
            attachment_bundles.append(
                FlowAttachmentBundle(
                    flow=flow.name,
                    filename=snapshot.filename,
                    content=snapshot.content,
                    git_repository=_attachment_git_repository(draft_attachment),
                    git_file_path=draft_attachment.git_file_path if draft_attachment else None,
                )
            )

    # ── Assemble bundle ──
    export_data: dict = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "flows": [flow_bundle.model_dump(mode="json", exclude_none=True)],
        "flow_defaults": FLOW_DEFAULTS,
    }
    if subscription_bundles:
        export_data["flow_subscriptions"] = [
            b.model_dump(mode="json", exclude_none=True) for b in subscription_bundles
        ]
    if attachment_bundles:
        export_data["flow_attachments"] = [
            b.model_dump(mode="json", exclude_none=True) for b in attachment_bundles
        ]

    return yaml.dump(
        export_data,
        Dumper=IndentedDumper,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    )
