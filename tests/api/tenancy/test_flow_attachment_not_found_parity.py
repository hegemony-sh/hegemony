# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Attachment 404s must not reveal whether a flow/attachment pair exists.

``flow_attachments`` rows carry no ``org_id``, so the session scoping guard
does not reach a lookup by attachment id — only the owning flow is scoped.
A router that answered "Attachment not found" for a bad id but "Flow not
found" for an unreadable flow would therefore confirm, to a caller in another
org, that a given (flow_id, attachment_id) pair exists. Every by-id attachment
route must answer both failure modes identically.
"""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    FlowAttachment as FlowAttachmentModel,
    FlowDefinition as FlowDefinitionModel,
)
from apps.api.routers.flows import (
    delete_flow_attachment,
    download_flow_attachment,
    get_flow_attachment,
    update_flow_attachment,
)
from apps.api.schemas import FlowAttachmentUpdate
from tests.tenancy_helpers import org_ctx


class _StubPrincipal:
    sub = "test-user-sub"
    username = "testuser"
    realm_roles: list[str] = []
    client_roles: list[str] = []
    groups: list[str] = []


_principal = _StubPrincipal()


@pytest.fixture
async def flow_in_org_a(db_session: AsyncSession, default_org):
    """A flow owned by org A, holding one attachment."""
    flow = FlowDefinitionModel(
        id=uuid4(),
        name="Org A Flow",
        definition_json={"graph": {"nodes": [], "edges": []}, "target_roles": [], "inputs": {}},
        committed_version=1,
        org_id=default_org.id,
    )
    db_session.add(flow)
    await db_session.flush()

    attachment = FlowAttachmentModel(
        id=uuid4(),
        flow_id=flow.id,
        filename="secret.py",
        content="token = 'hunter2'",
        content_hash="1" * 64,
        size_bytes=17,
        created_by=_principal.sub,
    )
    db_session.add(attachment)
    await db_session.commit()
    await db_session.refresh(flow)
    await db_session.refresh(attachment)
    return flow, attachment


async def _details_for(db_session, flow, attachment, org) -> list[tuple[str, str]]:
    """Collect the 404 detail each by-id route gives for real vs bogus ids."""
    missing = uuid4()
    details: list[tuple[str, str]] = []

    for label, real_call, bogus_call in (
        (
            "get",
            get_flow_attachment(flow.id, attachment.id, org=org, db=db_session),
            get_flow_attachment(flow.id, missing, org=org, db=db_session),
        ),
        (
            "download",
            download_flow_attachment(flow.id, attachment.id, org=org, db=db_session),
            download_flow_attachment(flow.id, missing, org=org, db=db_session),
        ),
        (
            "update",
            update_flow_attachment(
                flow.id,
                attachment.id,
                FlowAttachmentUpdate(content="owned"),
                principal=_principal,
                org=org,
                db=db_session,
            ),
            update_flow_attachment(
                flow.id,
                missing,
                FlowAttachmentUpdate(content="owned"),
                principal=_principal,
                org=org,
                db=db_session,
            ),
        ),
        (
            "delete",
            delete_flow_attachment(
                flow.id, attachment.id, principal=_principal, org=org, db=db_session
            ),
            delete_flow_attachment(flow.id, missing, principal=_principal, org=org, db=db_session),
        ),
    ):
        for kind, coro in (("real", real_call), ("bogus", bogus_call)):
            with pytest.raises(HTTPException) as exc:
                await coro
            assert exc.value.status_code == 404, f"{label}/{kind}"
            details.append((f"{label}/{kind}", str(exc.value.detail)))

    return details


@pytest.mark.asyncio
async def test_cross_org_attachment_404s_are_indistinguishable(
    db_session: AsyncSession, flow_in_org_a, second_org
) -> None:
    """Org B cannot tell a real attachment id from a made-up one."""
    flow, attachment = flow_in_org_a

    details = await _details_for(db_session, flow, attachment, org_ctx(second_org))

    messages = {detail for _, detail in details}
    assert len(messages) == 1, f"404 details leak existence across orgs: {details}"


@pytest.mark.asyncio
async def test_attachment_content_is_not_disclosed_across_orgs(
    db_session: AsyncSession, flow_in_org_a, second_org
) -> None:
    """The generic 404 never carries the attachment's filename or content."""
    flow, attachment = flow_in_org_a

    details = await _details_for(db_session, flow, attachment, org_ctx(second_org))

    for label, detail in details:
        assert attachment.filename not in detail, label
        assert "hunter2" not in detail, label


@pytest.mark.asyncio
async def test_owning_org_still_gets_404_for_an_unknown_attachment(
    db_session: AsyncSession, flow_in_org_a, default_org
) -> None:
    """Parity must not come from breaking the in-org lookup."""
    flow, attachment = flow_in_org_a
    org = org_ctx(default_org)

    detail = await get_flow_attachment(flow.id, attachment.id, org=org, db=db_session)
    assert detail.content == "token = 'hunter2'"

    with pytest.raises(HTTPException) as exc:
        await get_flow_attachment(flow.id, uuid4(), org=org, db=db_session)
    assert exc.value.status_code == 404
