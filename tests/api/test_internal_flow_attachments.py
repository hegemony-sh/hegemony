# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for internal flow attachments endpoint behavior."""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowAttachment
from apps.api.routers.internal import get_flow_attachments_internal


@pytest.mark.asyncio
async def test_get_flow_attachments_internal_returns_404_for_missing_flow(
    db_session: AsyncSession,
) -> None:
    """Missing flow IDs should return 404 instead of empty attachment lists."""
    with pytest.raises(HTTPException) as exc_info:
        await get_flow_attachments_internal(flow_id=uuid4(), db=db_session)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Flow not found"


@pytest.mark.asyncio
async def test_get_flow_attachments_internal_returns_attachment_content(
    db_session: AsyncSession, sample_flow
) -> None:
    """Existing flow attachments should be returned with content."""
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="config/settings.yaml",
        content="key: value",
        content_hash="a" * 64,
        size_bytes=10,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()

    response = await get_flow_attachments_internal(flow_id=sample_flow.id, db=db_session)

    assert len(response) == 1
    assert response[0].filename == "config/settings.yaml"
    assert response[0].content == "key: value"
