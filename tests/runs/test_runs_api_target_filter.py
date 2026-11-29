# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the run list's ``target_*`` filters (runs by the device they targeted)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    Organization,
    Run as RunModel,
    RunTarget as RunTargetModel,
)
from apps.api.routers.runs import list_runs
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx

PROVIDER = "netbox:primary"


def _build_run(name: str, *, parent_run_id=None, org_id=None, age_minutes: int = 0) -> RunModel:
    run = RunModel(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name="Flow A",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC) - timedelta(minutes=age_minutes),
        parent_run_id=parent_run_id,
    )
    if org_id is not None:
        run.org_id = org_id
    return run


def _target(
    run: RunModel,
    *,
    provider_id: str | None = PROVIDER,
    external_id: str | None = "1042",
    device_id: UUID | None = None,
    role: str = "devices",
) -> RunTargetModel:
    return RunTargetModel(
        run_id=run.id,
        target_role=role,
        selector_type="role",
        device_id=device_id,
        provider_id=provider_id,
        external_id=external_id,
        display_name="edge-1",
        attrs={},
    )


async def _device(db: AsyncSession, name: str) -> UUID:
    device = Device(
        id=uuid4(),
        provider_id="local",
        external_id=None,
        display_name=name,
        name=name,
        hostname=f"{name}.example.test",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        mgmt_ips=["192.0.2.10"],
        platform="ios-xe",
        attributes={},
        access_config={},
        tags={},
        tags_local={},
    )
    db.add(device)
    await db.flush()
    return device.id


async def _list(db: AsyncSession, org=DEFAULT_ORG_CTX, **filters):
    return await list_runs(org=org, db=db, page=1, per_page=50, include_deleted=False, **filters)


@pytest.mark.asyncio
async def test_target_provider_and_external_id_match_exactly(db_session: AsyncSession) -> None:
    hit = _build_run("hit")
    other_device = _build_run("other device")
    other_provider = _build_run("other provider")
    untargeted = _build_run("untargeted")
    db_session.add_all([hit, other_device, other_provider, untargeted])
    await db_session.flush()
    db_session.add_all(
        [
            _target(hit),
            _target(other_device, external_id="10420"),
            _target(other_provider, provider_id="netbox:other"),
        ]
    )
    await db_session.commit()

    runs = await _list(db_session, target_provider_id=PROVIDER, target_external_id="1042")

    assert runs.total == 1
    assert [item.name for item in runs.items] == ["hit"]


@pytest.mark.asyncio
async def test_run_with_several_matching_targets_is_listed_once(db_session: AsyncSession) -> None:
    run = _build_run("two roles")
    db_session.add(run)
    await db_session.flush()
    db_session.add_all([_target(run, role="primary"), _target(run, role="backup")])
    await db_session.commit()

    runs = await _list(db_session, target_provider_id=PROVIDER, target_external_id="1042")

    assert runs.total == 1
    assert [item.name for item in runs.items] == ["two roles"]


@pytest.mark.asyncio
async def test_target_provider_alone_lists_every_run_of_that_provider(
    db_session: AsyncSession,
) -> None:
    first = _build_run("first")
    second = _build_run("second")
    elsewhere = _build_run("elsewhere")
    db_session.add_all([first, second, elsewhere])
    await db_session.flush()
    db_session.add_all(
        [
            _target(first),
            _target(second, external_id="7"),
            _target(elsewhere, provider_id="local", external_id=None),
        ]
    )
    await db_session.commit()

    runs = await _list(db_session, target_provider_id=PROVIDER)

    assert {item.name for item in runs.items} == {"first", "second"}


@pytest.mark.asyncio
async def test_target_device_id(db_session: AsyncSession) -> None:
    device_id = await _device(db_session, "edge-1")
    other_device_id = await _device(db_session, "edge-2")
    hit = _build_run("hit")
    miss = _build_run("miss")
    db_session.add_all([hit, miss])
    await db_session.flush()
    db_session.add_all(
        [_target(hit, device_id=device_id), _target(miss, device_id=other_device_id)]
    )
    await db_session.commit()

    runs = await _list(db_session, target_device_id=device_id)

    assert [item.name for item in runs.items] == ["hit"]


@pytest.mark.asyncio
async def test_target_filters_combine(db_session: AsyncSession) -> None:
    device_id = await _device(db_session, "edge-1")
    both = _build_run("both")
    external_only = _build_run("external only")
    db_session.add_all([both, external_only])
    await db_session.flush()
    db_session.add_all([_target(both, device_id=device_id), _target(external_only)])
    await db_session.commit()

    runs = await _list(
        db_session,
        target_provider_id=PROVIDER,
        target_external_id="1042",
        target_device_id=device_id,
    )

    assert [item.name for item in runs.items] == ["both"]


@pytest.mark.asyncio
async def test_child_runs_match_only_by_their_own_targets(db_session: AsyncSession) -> None:
    """A parent is not listed for its child's target, nor a child for its parent's."""
    targeting_parent = _build_run("targeting parent", age_minutes=3)
    untargeted_parent = _build_run("untargeted parent", age_minutes=2)
    db_session.add_all([targeting_parent, untargeted_parent])
    await db_session.flush()
    child_of_targeting = _build_run(
        "child of targeting", parent_run_id=targeting_parent.id, age_minutes=1
    )
    targeting_child = _build_run("targeting child", parent_run_id=untargeted_parent.id)
    db_session.add_all([child_of_targeting, targeting_child])
    await db_session.flush()
    db_session.add_all([_target(targeting_parent), _target(targeting_child)])
    await db_session.commit()

    runs = await _list(db_session, target_provider_id=PROVIDER, target_external_id="1042")

    # Newest first, as the list sorts by default.
    assert [item.name for item in runs.items] == ["targeting child", "targeting parent"]

    top_level = await _list(
        db_session, target_provider_id=PROVIDER, target_external_id="1042", top_level=True
    )
    assert [item.name for item in top_level.items] == ["targeting parent"]


@pytest.mark.asyncio
async def test_target_filter_keeps_org_read_rules(db_session: AsyncSession) -> None:
    other_org = Organization(id=uuid4(), name="Other", slug="other")
    db_session.add(other_org)
    await db_session.flush()
    ours = _build_run("ours")
    theirs = _build_run("theirs", org_id=other_org.id)
    db_session.add_all([ours, theirs])
    await db_session.flush()
    db_session.add_all([_target(ours), _target(theirs)])
    await db_session.commit()

    runs = await _list(db_session, target_provider_id=PROVIDER, target_external_id="1042")
    assert [item.name for item in runs.items] == ["ours"]

    other = await _list(
        db_session,
        org=org_ctx(other_org),
        target_provider_id=PROVIDER,
        target_external_id="1042",
    )
    assert [item.name for item in other.items] == ["theirs"]


@pytest.mark.asyncio
async def test_target_external_id_requires_provider(db_session: AsyncSession) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _list(db_session, target_external_id="1042")

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_blank_target_filters_are_ignored(db_session: AsyncSession) -> None:
    run = _build_run("any")
    db_session.add(run)
    await db_session.commit()

    runs = await _list(db_session, target_provider_id="  ", target_external_id="")

    assert runs.total == 1
