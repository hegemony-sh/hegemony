# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sub-resource reads must survive a soft-deleted flow.

The flow detail page loads soft-deleted flows on purpose (``GET
/flows/{id}?include_deleted=true``) so they can be reviewed and restored. Its
sub-resource reads therefore have to load too, or tabs on a page the flow
itself renders fine fail with an error. Writes stay strict: a soft-deleted
flow is not editable.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    FlowAttachment as FlowAttachmentModel,
    FlowDefinition as FlowDefinitionModel,
)
from apps.api.routers.flow_interface import get_interface
from apps.api.routers.flow_subscriptions import list_subscriptions
from apps.api.routers.flows import (
    bulk_create_flow_attachments,
    bulk_rename_flow_attachments,
    create_flow_attachment,
    delete_flow_attachment,
    delete_flow_attachment_folder,
    download_flow_attachment,
    download_flow_attachments_archive,
    get_flow,
    get_flow_attachment,
    list_flow_attachments,
    update_flow_attachment,
)
from apps.api.schemas import (
    BulkAttachmentCreateRequest,
    BulkAttachmentItem,
    BulkAttachmentRenameItem,
    BulkAttachmentRenameRequest,
    FlowAttachmentCreate,
    FlowAttachmentUpdate,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX


class _StubPrincipal:
    sub = "test-user-sub"
    username = "testuser"
    realm_roles: list[str] = []
    client_roles: list[str] = []
    groups: list[str] = []


_principal = _StubPrincipal()


@pytest.fixture
async def deleted_flow(db_session: AsyncSession) -> FlowDefinitionModel:
    """A soft-deleted flow that still owns an attachment."""
    flow = FlowDefinitionModel(
        id=uuid4(),
        name="Soft Deleted Flow",
        description="Soft-deleted flow retaining its attachments",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "target_roles": [],
            "inputs": {},
        },
        committed_version=1,
        deleted_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    attachment = FlowAttachmentModel(
        id=uuid4(),
        flow_id=flow.id,
        filename="scripts/backup.py",
        content="print('backup')",
        content_hash="0" * 64,
        size_bytes=15,
        created_by=_principal.sub,
    )
    db_session.add(attachment)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


async def _attachment_id(db_session: AsyncSession, flow_id: UUID) -> UUID:
    attachments = await list_flow_attachments(flow_id, db=db_session, org=DEFAULT_ORG_CTX)
    return attachments[0].id


@pytest.mark.asyncio
async def test_flow_detail_still_loads_a_soft_deleted_flow(
    db_session: AsyncSession, deleted_flow: FlowDefinitionModel
) -> None:
    """Baseline: the page the sub-resources hang off renders."""
    flow = await get_flow(deleted_flow.id, db=db_session, include_deleted=True)
    assert flow.deleted_at is not None

    # The Configuration tab has always tolerated deleted flows.
    assert await list_subscriptions(deleted_flow.id, db=db_session, org=DEFAULT_ORG_CTX) == []


@pytest.mark.asyncio
async def test_list_attachments_admits_a_soft_deleted_flow(
    db_session: AsyncSession, deleted_flow: FlowDefinitionModel
) -> None:
    """The Files tab lists the attachments soft delete preserved."""
    attachments = await list_flow_attachments(deleted_flow.id, db=db_session, org=DEFAULT_ORG_CTX)

    assert [a.filename for a in attachments] == ["scripts/backup.py"]


@pytest.mark.asyncio
async def test_attachment_reads_admit_a_soft_deleted_flow(
    db_session: AsyncSession, deleted_flow: FlowDefinitionModel
) -> None:
    """Preview, download and archive work like they do on a live flow."""
    attachment_id = await _attachment_id(db_session, deleted_flow.id)

    detail = await get_flow_attachment(
        deleted_flow.id, attachment_id, db=db_session, org=DEFAULT_ORG_CTX
    )
    assert detail.content == "print('backup')"

    download = await download_flow_attachment(
        deleted_flow.id, attachment_id, db=db_session, org=DEFAULT_ORG_CTX
    )
    assert download.status_code == 200

    archive = await download_flow_attachments_archive(
        deleted_flow.id, db=db_session, org=DEFAULT_ORG_CTX
    )
    assert archive.status_code == 200


@pytest.mark.asyncio
async def test_interface_read_admits_a_soft_deleted_flow(
    db_session: AsyncSession, deleted_flow: FlowDefinitionModel
) -> None:
    """Parameters and target roles render on the detail page of a deleted flow."""
    response = await get_interface(deleted_flow.id, principal=_principal, db=db_session)

    assert response.graph is not None


@pytest.mark.asyncio
async def test_attachment_writes_still_reject_a_soft_deleted_flow(
    db_session: AsyncSession, deleted_flow: FlowDefinitionModel
) -> None:
    """Read tolerance must not leak into the mutation paths.

    ``_ensure_flow_api_mutable`` only guards read-only sync mode, so each write
    path owns its own soft-delete check — this pins them all.
    """
    attachment_id = await _attachment_id(db_session, deleted_flow.id)

    with pytest.raises(HTTPException) as create_exc:
        await create_flow_attachment(
            deleted_flow.id,
            FlowAttachmentCreate(filename="new.py", content="x = 1"),
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert create_exc.value.status_code == 404

    with pytest.raises(HTTPException) as update_exc:
        await update_flow_attachment(
            deleted_flow.id,
            attachment_id,
            FlowAttachmentUpdate(content="x = 2"),
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert update_exc.value.status_code == 404

    with pytest.raises(HTTPException) as delete_exc:
        await delete_flow_attachment(
            deleted_flow.id,
            attachment_id,
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert delete_exc.value.status_code == 404

    with pytest.raises(HTTPException) as folder_exc:
        await delete_flow_attachment_folder(
            deleted_flow.id,
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            folder_path="scripts",
            db=db_session,
        )
    assert folder_exc.value.status_code == 404

    with pytest.raises(HTTPException) as bulk_create_exc:
        await bulk_create_flow_attachments(
            deleted_flow.id,
            BulkAttachmentCreateRequest(
                items=[BulkAttachmentItem(filename="bulk.py", content="y = 1")],
                on_conflict="skip",
            ),
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert bulk_create_exc.value.status_code == 404

    with pytest.raises(HTTPException) as bulk_rename_exc:
        await bulk_rename_flow_attachments(
            deleted_flow.id,
            BulkAttachmentRenameRequest(
                items=[
                    BulkAttachmentRenameItem(
                        attachment_id=attachment_id, new_filename="moved/backup.py"
                    )
                ]
            ),
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert bulk_rename_exc.value.status_code == 404


@pytest.mark.asyncio
async def test_attachment_reads_still_404_for_an_unknown_flow(db_session: AsyncSession) -> None:
    """Deleted tolerance is not blanket tolerance."""
    with pytest.raises(HTTPException) as exc:
        await list_flow_attachments(uuid4(), db=db_session, org=DEFAULT_ORG_CTX)
    assert exc.value.status_code == 404
