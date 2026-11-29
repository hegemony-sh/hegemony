# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the organization health endpoint behind the Home page card."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    ApprovalRequest,
    FlowDefinition,
    InventoryProviderConfig,
    Organization,
    OrgMembership,
    Run,
    Schedule,
    User,
)
from apps.api.routers.dashboard import (
    BUSIEST_ACTOR_LIMIT,
    DEFAULT_WINDOW_DAYS,
    SCHEDULE_OVERDUE_POLL_MULTIPLE,
    get_org_health,
)
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import ApprovalStatus, RunStatus, ScheduleStatus, ScheduleType
from packages.core.settings import get_settings
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars, org_ctx


@pytest_asyncio.fixture
async def shared_org(db_session: AsyncSession):
    """The designated shared organization, whose rows are read-only elsewhere."""
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


def _grace_seconds() -> float:
    """The schedule overdue threshold, derived the same way the router does."""
    return float(get_settings().schedule_poll_interval_seconds * SCHEDULE_OVERDUE_POLL_MULTIPLE)


def _add_member(
    db: AsyncSession,
    *,
    role: str,
    org_id=None,
    is_active: bool = True,
    username: str | None = None,
    last_login_ago: timedelta | None = None,
) -> User:
    """Add a user with a membership in the given org (default org if omitted)."""
    user = User(
        id=uuid4(),
        sub=f"sub-{uuid4().hex[:12]}",
        username=username or f"user-{uuid4().hex[:8]}",
        is_active=is_active,
        last_login_at=(datetime.now(UTC) - last_login_ago) if last_login_ago else None,
    )
    db.add(user)
    db.add(
        OrgMembership(
            user_id=user.id, org_id=org_id if org_id is not None else DEFAULT_ORG_ID, role=role
        )
    )
    return user


def _add_flow(db: AsyncSession, *, name: str, org_id=None) -> FlowDefinition:
    """Runs carry an FK to their flow, so failing-flow rows need a real one."""
    flow = FlowDefinition(id=uuid4(), name=name, definition_json={}, version=1)
    if org_id is not None:
        flow.org_id = org_id
    db.add(flow)
    return flow


def _add_run(
    db: AsyncSession,
    *,
    status: RunStatus,
    flow_name: str = "Flow A",
    flow_id=None,
    finished_ago: timedelta | None = timedelta(hours=1),
    created_ago: timedelta = timedelta(hours=2),
    created_by: str | None = "alice",
    org_id=None,
) -> Run:
    now = datetime.now(UTC)
    run = Run(
        id=uuid4(),
        name=f"run-{uuid4().hex[:8]}",
        flow_id=flow_id,
        flow_version=1,
        flow_name=flow_name,
        workflow_id=f"wf-{uuid4().hex[:12]}",
        status=status,
        created_at=now - created_ago,
        finished_at=(now - finished_ago) if finished_ago is not None else None,
    )
    if org_id is not None:
        run.org_id = org_id
    db.add(run)
    # Assigned after construction, matching how the other dashboard tests set
    # the actor: it is an audit column, not a constructor argument.
    run.created_by = created_by
    return run


def _add_pending_approval(
    db: AsyncSession, run: Run, *, requested_ago: timedelta, org_id=None
) -> None:
    approval = ApprovalRequest(
        run_id=run.id,
        step_id=f"approve-{uuid4().hex[:6]}",
        title="Approve the thing",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC) - requested_ago,
    )
    # Without an explicit org the flush guard stamps the ambient one, which
    # would quietly file another tenant's approval under the default org.
    if org_id is not None:
        approval.org_id = org_id
    db.add(approval)


def _add_schedule(db: AsyncSession, *, due_ago: timedelta | None, org_id=None) -> Schedule:
    now = datetime.now(UTC)
    schedule = Schedule(
        id=uuid4(),
        name=f"schedule-{uuid4().hex[:8]}",
        flow_id=None,
        flow_name="Flow A",
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        interval_seconds=3600,
        next_run_at=(now - due_ago) if due_ago is not None else now + timedelta(hours=1),
    )
    if org_id is not None:
        schedule.org_id = org_id
    db.add(schedule)
    return schedule


def _add_provider(
    db: AsyncSession, *, last_sync_status: str | None, org_id=None, name=None
) -> None:
    provider = InventoryProviderConfig(
        id=f"netbox:{name or uuid4().hex[:8]}",
        provider_type="netbox",
        name=name or uuid4().hex[:8],
        enabled=True,
        config={},
        last_sync_status=last_sync_status,
    )
    if org_id is not None:
        provider.org_id = org_id
    db.add(provider)


@pytest.mark.asyncio
async def test_a_quiet_organization_is_healthy(db_session: AsyncSession):
    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.status == "healthy"
    assert health.org_id == DEFAULT_ORG_CTX.org_id
    assert health.org_slug == DEFAULT_ORG_CTX.org_slug
    assert health.members.total == 0
    assert health.approvals.pending == 0
    assert health.approvals.oldest_pending_seconds is None
    assert health.approvals.unattended is False
    assert health.schedules.active == 0
    assert health.schedules.overdue == 0
    # The grace period is derived from the scheduler's own poll interval, not
    # picked; the card renders it, so it has to be a real number.
    assert health.schedules.overdue_after_seconds == _grace_seconds()
    assert health.inventory_sync.total == 0
    assert health.failing_flows == []
    assert health.generated_at.tzinfo is not None


@pytest.mark.asyncio
async def test_members_are_counted_by_what_their_role_permits(db_session: AsyncSession):
    _add_member(db_session, role="admin")
    _add_member(db_session, role="approver")
    _add_member(db_session, role="operator")
    _add_member(db_session, role="viewer")
    # A deactivated approver cannot sign in, so they are not coverage.
    _add_member(db_session, role="approver", is_active=False)
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.members.total == 4
    assert health.members.admins == 1
    # admin expands to include approver, so it counts toward coverage too.
    assert health.members.approvers == 2


@pytest.mark.asyncio
async def test_pending_approvals_with_nobody_to_decide_them_need_attention(
    db_session: AsyncSession,
):
    run = _add_run(db_session, status=RunStatus.WAITING_APPROVAL, finished_ago=None)
    _add_pending_approval(db_session, run, requested_ago=timedelta(hours=3))
    _add_member(db_session, role="operator")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.approvals.pending == 1
    assert health.approvals.unattended is True
    assert health.status == "attention"
    assert health.approvals.oldest_pending_seconds is not None
    assert 3 * 3600 - 60 < health.approvals.oldest_pending_seconds < 3 * 3600 + 60


@pytest.mark.asyncio
async def test_an_approver_in_the_organization_clears_the_flag(db_session: AsyncSession):
    run = _add_run(db_session, status=RunStatus.WAITING_APPROVAL, finished_ago=None)
    _add_pending_approval(db_session, run, requested_ago=timedelta(minutes=5))
    _add_member(db_session, role="approver")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.approvals.pending == 1
    assert health.approvals.unattended is False
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_the_oldest_pending_approval_sets_the_age(db_session: AsyncSession):
    run = _add_run(db_session, status=RunStatus.WAITING_APPROVAL, finished_ago=None)
    _add_pending_approval(db_session, run, requested_ago=timedelta(minutes=10))
    _add_pending_approval(db_session, run, requested_ago=timedelta(hours=6))
    _add_member(db_session, role="admin")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.approvals.pending == 2
    assert health.approvals.oldest_pending_seconds is not None
    assert health.approvals.oldest_pending_seconds > 5 * 3600


@pytest.mark.asyncio
async def test_schedules_get_a_grace_period_before_counting_as_overdue(
    db_session: AsyncSession,
):
    grace = _grace_seconds()
    # Due, but inside the window the scheduler is allowed to take.
    _add_schedule(db_session, due_ago=timedelta(seconds=grace / 2))
    # Long past due: the scheduler should have fired this.
    _add_schedule(db_session, due_ago=timedelta(seconds=grace * 3))
    # Not due yet.
    _add_schedule(db_session, due_ago=None)
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.schedules.active == 3
    assert health.schedules.overdue == 1
    assert health.status == "attention"


@pytest.mark.asyncio
async def test_a_failing_provider_needs_attention(db_session: AsyncSession):
    _add_provider(db_session, last_sync_status="ok", name="good")
    _add_provider(db_session, last_sync_status="error", name="broken")
    _add_provider(db_session, last_sync_status=None, name="fresh")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.inventory_sync.total == 3
    assert health.inventory_sync.ok == 1
    assert health.inventory_sync.failing == 1
    assert health.inventory_sync.never_synced == 1
    assert health.status == "attention"


@pytest.mark.asyncio
async def test_failing_flows_rank_by_failures_without_flipping_the_verdict(
    db_session: AsyncSession,
):
    noisy = _add_flow(db_session, name="Noisy Flow")
    quiet = _add_flow(db_session, name="Quiet Flow")
    fine = _add_flow(db_session, name="Fine Flow")
    ancient = _add_flow(db_session, name="Ancient Flow")
    await db_session.commit()

    for _ in range(3):
        _add_run(db_session, status=RunStatus.FAILED, flow_name="Noisy Flow", flow_id=noisy.id)
    _add_run(db_session, status=RunStatus.SUCCESS, flow_name="Noisy Flow", flow_id=noisy.id)
    _add_run(db_session, status=RunStatus.FAILED, flow_name="Quiet Flow", flow_id=quiet.id)
    # Healthy flow: nothing failed, so it never appears.
    _add_run(db_session, status=RunStatus.SUCCESS, flow_name="Fine Flow", flow_id=fine.id)
    # Older than the 24h window.
    _add_run(
        db_session,
        status=RunStatus.FAILED,
        flow_name="Ancient Flow",
        flow_id=ancient.id,
        finished_ago=timedelta(days=3),
    )
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert [entry.flow_name for entry in health.failing_flows] == ["Noisy Flow", "Quiet Flow"]
    assert health.failing_flows[0].failed_24h == 3
    # The denominator is what stops "3 of 4" reading like "3 of 400".
    assert health.failing_flows[0].finished_24h == 4
    assert health.failing_flows[0].flow_id == noisy.id
    # A failed run is an ordinary event; only stalled work sets the verdict.
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_another_organizations_trouble_is_not_reported_here(
    db_session: AsyncSession, second_org
):
    other = org_ctx(second_org)
    run = _add_run(
        db_session,
        status=RunStatus.WAITING_APPROVAL,
        finished_ago=None,
        org_id=second_org.id,
    )
    _add_pending_approval(db_session, run, requested_ago=timedelta(hours=1), org_id=second_org.id)
    _add_schedule(db_session, due_ago=timedelta(days=1), org_id=second_org.id)
    _add_provider(db_session, last_sync_status="error", org_id=second_org.id, name="theirs")
    _add_member(db_session, role="admin", org_id=second_org.id)
    their_flow = _add_flow(db_session, name="Their Flow", org_id=second_org.id)
    await db_session.commit()
    _add_run(
        db_session,
        status=RunStatus.FAILED,
        flow_name="Their Flow",
        flow_id=their_flow.id,
        org_id=second_org.id,
    )
    await db_session.commit()

    with org_context_vars(DEFAULT_ORG_ID):
        mine = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert mine.status == "healthy"
    assert mine.members.total == 0
    assert mine.approvals.pending == 0
    assert mine.schedules.overdue == 0
    assert mine.inventory_sync.total == 0
    assert mine.failing_flows == []

    # Same data, read as its owner: everything is there, so the assertions
    # above are about scoping and not about the fixtures failing to save.
    with org_context_vars(second_org.id):
        theirs = await get_org_health(org=other, _principal=None, db=db_session)

    assert theirs.status == "attention"
    assert theirs.members.total == 1
    assert theirs.approvals.pending == 1
    assert theirs.schedules.overdue == 1
    assert theirs.inventory_sync.failing == 1
    assert [entry.flow_name for entry in theirs.failing_flows] == ["Their Flow"]


@pytest.mark.asyncio
async def test_shared_organization_rows_are_not_this_admins_to_fix(
    db_session: AsyncSession, shared_org
):
    """The one place this endpoint departs from the rest of the dashboard.

    The shared org's rows are readable from every tenant, so /stats counts
    them. They are also un-writable from a consumer org, so reporting one as
    work here would be an alarm the reader has no way to clear.
    """
    _add_provider(db_session, last_sync_status="error", org_id=shared_org.id, name="shared-broken")
    _add_schedule(db_session, due_ago=timedelta(days=1), org_id=shared_org.id)
    await db_session.commit()

    with org_context_vars(DEFAULT_ORG_ID, shared_org.id):
        health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.inventory_sync.total == 0
    assert health.schedules.overdue == 0
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_members_are_bucketed_by_when_they_last_signed_in(db_session: AsyncSession):
    _add_member(db_session, role="operator", last_login_ago=timedelta(hours=2))
    _add_member(db_session, role="viewer", last_login_ago=timedelta(days=2))
    # Signed in, but not inside the default seven-day window.
    _add_member(db_session, role="viewer", last_login_ago=timedelta(days=30))
    # Invited and never onboarded.
    _add_member(db_session, role="viewer")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.window_days == DEFAULT_WINDOW_DAYS
    assert health.members.total == 4
    assert health.members.signed_in_recently == 2
    assert health.members.dormant == 1
    assert health.members.never_signed_in == 1
    # The three buckets partition the membership; a gap would mean a member
    # vanished from the card.
    assert (
        health.members.signed_in_recently + health.members.dormant + health.members.never_signed_in
        == health.members.total
    )


@pytest.mark.asyncio
async def test_the_sign_in_buckets_follow_the_selected_window(db_session: AsyncSession):
    _add_member(db_session, role="viewer", last_login_ago=timedelta(days=10))
    await db_session.commit()

    weekly = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)
    monthly = await get_org_health(
        org=DEFAULT_ORG_CTX, _principal=None, db=db_session, window_days=30
    )

    assert weekly.members.dormant == 1
    assert weekly.members.signed_in_recently == 0
    assert monthly.window_days == 30
    assert monthly.members.dormant == 0
    assert monthly.members.signed_in_recently == 1


@pytest.mark.asyncio
async def test_automation_is_separated_from_work_people_start_by_hand(
    db_session: AsyncSession,
):
    """The automation ratio is the reason the platform exists, so it is counted."""
    _add_run(db_session, status=RunStatus.SUCCESS, created_by="alice")
    _add_run(db_session, status=RunStatus.SUCCESS, created_by="bob")
    # A schedule-triggered run records no actor at all.
    _add_run(db_session, status=RunStatus.SUCCESS, created_by=None)
    _add_run(db_session, status=RunStatus.SUCCESS, created_by="webhook")
    # A nested run created by a parent flow's flow.run step.
    _add_run(db_session, status=RunStatus.SUCCESS, created_by="flow")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.activity.runs_by_people == 2
    assert health.activity.runs_by_automation == 3
    assert health.activity.contributors == 2
    assert {actor.actor for actor in health.activity.busiest_actors} == {"alice", "bob"}


@pytest.mark.asyncio
async def test_busiest_actors_rank_by_volume_and_carry_their_failures(
    db_session: AsyncSession,
):
    for _ in range(4):
        _add_run(db_session, status=RunStatus.SUCCESS, created_by="alice")
    _add_run(db_session, status=RunStatus.FAILED, created_by="alice")
    _add_run(db_session, status=RunStatus.FAILED, created_by="bob")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert [actor.actor for actor in health.activity.busiest_actors] == ["alice", "bob"]
    assert health.activity.busiest_actors[0].runs == 5
    assert health.activity.busiest_actors[0].failed == 1
    assert health.activity.busiest_actors[1].runs == 1
    assert health.activity.busiest_actors[1].failed == 1


@pytest.mark.asyncio
async def test_the_busiest_actor_table_is_capped(db_session: AsyncSession):
    for index in range(BUSIEST_ACTOR_LIMIT + 3):
        for _ in range(index + 1):
            _add_run(db_session, status=RunStatus.SUCCESS, created_by=f"user-{index}")
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert len(health.activity.busiest_actors) == BUSIEST_ACTOR_LIMIT
    # Capped from the top, not the bottom: the busiest person must be in it.
    assert health.activity.busiest_actors[0].actor == f"user-{BUSIEST_ACTOR_LIMIT + 2}"
    assert health.activity.contributors == BUSIEST_ACTOR_LIMIT + 3


@pytest.mark.asyncio
async def test_activity_counts_from_creation_not_completion(db_session: AsyncSession):
    """A run still going is activity; waiting for it to finish would understate it."""
    _add_run(
        db_session,
        status=RunStatus.RUNNING,
        created_by="alice",
        created_ago=timedelta(hours=1),
        finished_ago=None,
    )
    # Started before the window opened, so it is not this week's activity.
    _add_run(
        db_session,
        status=RunStatus.SUCCESS,
        created_by="bob",
        created_ago=timedelta(days=DEFAULT_WINDOW_DAYS + 2),
        finished_ago=timedelta(days=DEFAULT_WINDOW_DAYS + 1),
    )
    await db_session.commit()

    health = await get_org_health(org=DEFAULT_ORG_CTX, _principal=None, db=db_session)

    assert health.activity.runs_by_people == 1
    assert [actor.actor for actor in health.activity.busiest_actors] == ["alice"]
