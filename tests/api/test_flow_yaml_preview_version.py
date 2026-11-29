# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The YAML preview of a committed version, next to the draft preview.

The flow editor compares the two texts to show what a commit would change, so
they must differ exactly where the draft differs from the commit.
"""

import copy
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowAttachment
from apps.api.routers.flows import commit_flow, get_flow_yaml_preview
from apps.api.schemas import FlowCommitRequest


class _StubPrincipal:
    sub = "test-user-sub"
    username = "testuser"
    realm_roles: list[str] = []
    client_roles: list[str] = []
    groups: list[str] = []

    def has_role(self, role: str) -> bool:
        return False


async def _preview(db: AsyncSession, flow_id, version: int | None = None) -> str:
    response = await get_flow_yaml_preview(flow_id=flow_id, version=version, db=db)
    return response.body.decode()


@pytest.mark.asyncio
async def test_committed_preview_equals_draft_preview_right_after_commit(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    db_session.add(
        FlowAttachment(
            id=uuid4(),
            flow_id=sample_flow.id,
            filename="scripts/check.py",
            content="print('v1')\n",
            content_hash="1" * 64,
            size_bytes=12,
            created_by="tester",
        )
    )
    await db_session.commit()
    committed = await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )

    draft_yaml = await _preview(db_session, sample_flow.id)
    committed_yaml = await _preview(db_session, sample_flow.id, committed.version)

    assert "scripts/check.py" in draft_yaml
    assert committed_yaml == draft_yaml


@pytest.mark.asyncio
async def test_committed_preview_keeps_the_committed_definition_and_attachments(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/check.py",
        content="print('committed')\n",
        content_hash="1" * 64,
        size_bytes=19,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()
    committed = await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )
    yaml_at_commit = await _preview(db_session, sample_flow.id)

    # Change the draft: a step name, an attachment, and a new file.
    definition = copy.deepcopy(sample_flow.definition_json)
    step_node = next(n for n in definition["nodes"] if n.get("node_type") == "step")
    step_node["step"]["name"] = "Renamed only in the draft"
    sample_flow.definition_json = definition
    attachment.content = "print('draft')\n"
    db_session.add(
        FlowAttachment(
            id=uuid4(),
            flow_id=sample_flow.id,
            filename="draft-only.txt",
            content="draft only",
            content_hash="2" * 64,
            size_bytes=10,
            created_by="tester",
        )
    )
    await db_session.commit()

    draft_yaml = await _preview(db_session, sample_flow.id)
    committed_yaml = await _preview(db_session, sample_flow.id, committed.version)

    assert "Renamed only in the draft" in draft_yaml
    assert "print('draft')" in draft_yaml
    assert "draft-only.txt" in draft_yaml
    assert committed_yaml == yaml_at_commit


@pytest.mark.asyncio
async def test_preview_of_unknown_version_is_not_found(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _preview(db_session, sample_flow.id, 99)

    assert exc_info.value.status_code == 404
