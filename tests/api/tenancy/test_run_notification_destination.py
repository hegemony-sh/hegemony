# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run's step reads only its own organization's, or the shared one's, destinations."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from apps.api.models import NotificationDestination, Organization, Run
from apps.api.routers.internal import get_run_notification_destination_internal
from packages.core.enums import RunStatus


def _destination(org_id, *, enabled: bool = True) -> NotificationDestination:
    return NotificationDestination(
        id=uuid4(),
        org_id=org_id,
        name=f"Channel {uuid4().hex[:6]}",
        type="email",
        enabled=enabled,
        config_json={"to": ["ops@example.test"]},
    )


@pytest_asyncio.fixture
async def shared_org(db_session):
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Standards", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    return org


async def _get(db_session, run_id, destination_id):
    return await get_run_notification_destination_internal(
        run_id=run_id, destination_id=destination_id, db=db_session
    )


@pytest.mark.asyncio
async def test_the_runs_own_destination(db_session, default_org, sample_run):
    destination = _destination(default_org.id)
    db_session.add(destination)
    await db_session.commit()

    body = await _get(db_session, sample_run.id, destination.id)
    assert body == {
        "id": str(destination.id),
        "name": destination.name,
        "type": "email",
        "config_json": {"to": ["ops@example.test"]},
    }


@pytest.mark.asyncio
async def test_a_shared_organizations_destination(db_session, shared_org, sample_run):
    destination = _destination(shared_org.id)
    db_session.add(destination)
    await db_session.commit()

    assert (await _get(db_session, sample_run.id, destination.id))["id"] == str(destination.id)


@pytest.mark.asyncio
async def test_another_organizations_destination_is_404(db_session, second_org, sample_run):
    """Not 403: a run must not learn that another organization's destination exists."""
    destination = _destination(second_org.id)
    db_session.add(destination)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await _get(db_session, sample_run.id, destination.id)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_a_disabled_destination_is_404(db_session, default_org, sample_run):
    destination = _destination(default_org.id, enabled=False)
    db_session.add(destination)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await _get(db_session, sample_run.id, destination.id)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_a_deleted_destination_is_404(db_session, default_org, sample_run):
    destination = _destination(default_org.id)
    destination.deleted_at = datetime.now(UTC)
    db_session.add(destination)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await _get(db_session, sample_run.id, destination.id)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_the_shared_organizations_own_run_uses_its_own_destinations(
    db_session, shared_org, second_org, sample_flow
):
    """A run of the shared organization itself sees no other organization's destinations."""
    run = Run(
        id=uuid4(),
        org_id=shared_org.id,
        name="Shared org run",
        flow_id=sample_flow.id,
        flow_version=sample_flow.version,
        flow_name=sample_flow.name,
        workflow_id=f"test-workflow-{uuid4().hex[:8]}",
        status=RunStatus.PENDING,
    )
    own = _destination(shared_org.id)
    theirs = _destination(second_org.id)
    db_session.add_all([run, own, theirs])
    await db_session.commit()

    assert (await _get(db_session, run.id, own.id))["id"] == str(own.id)
    with pytest.raises(HTTPException):
        await _get(db_session, run.id, theirs.id)


@pytest.mark.asyncio
async def test_an_unknown_run_is_404(db_session, default_org):
    destination = _destination(default_org.id)
    db_session.add(destination)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await _get(db_session, uuid4(), destination.id)
    assert exc.value.status_code == 404
