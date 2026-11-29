# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the Home page dashboard stats endpoint."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import (
    ApprovalRequest,
    Device,
    FlowDefinition,
    GitRepository,
    Run,
    Schedule,
    Secret,
    Site,
    Variable,
    WebhookEndpoint,
    WorkerHeartbeat,
)
from apps.api.routers import dashboard
from apps.api.routers.dashboard import (
    DEFAULT_WINDOW_DAYS,
    RECENT_RUNS_LIMIT,
    get_dashboard_stats,
)
from apps.api.tenancy import DEFAULT_ORG_ID, OrgContext
from packages.core.enums import ApprovalStatus, RunStatus, ScheduleStatus, ScheduleType
from packages.core.settings import get_settings
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.fixture(autouse=True)
def _isolate_org_stats_cache():
    """Keep each test out of the others' organization snapshot.

    The organization-wide half of the response is cached for a few seconds and
    keyed by (org, window). Every test here uses the same default org, so
    without a reset the first test's figures would be served to the rest.
    """
    dashboard.reset_org_stats_cache()
    yield
    dashboard.reset_org_stats_cache()


def _principal(username: str = "alice", sub: str = "sub-alice") -> Principal:
    """Signed-in caller; runs record the username as their actor."""
    return Principal(sub=sub, username=username)


def _make_run(
    db: AsyncSession,
    *,
    status: RunStatus,
    name: str = "run",
    created_ago: timedelta = timedelta(),
    finished_ago: timedelta | None = None,
    ran_for: timedelta | None = None,
    org_id=None,
    deleted: bool = False,
) -> Run:
    now = datetime.now(UTC)
    finished_at = (now - finished_ago) if finished_ago is not None else None
    run = Run(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name="Test Flow",
        workflow_id=f"wf-{uuid4().hex[:12]}",
        status=status,
        created_at=now - created_ago,
        # Duration is derived from the timestamps rather than stored, so a run
        # only has one once both ends are set.
        started_at=(finished_at - ran_for) if (finished_at and ran_for) else None,
        finished_at=finished_at,
        deleted_at=now if deleted else None,
    )
    if org_id is not None:
        run.org_id = org_id
    db.add(run)
    return run


@pytest.mark.asyncio
async def test_empty_platform_returns_zeroed_snapshot(db_session: AsyncSession):
    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert stats.active_runs.total == 0
    assert stats.runs_24h.total == 0
    assert stats.runs_window.total == 0
    assert stats.pending_approvals == 0
    assert stats.resources.flows == 0
    assert stats.resources.devices == 0
    assert stats.recent_runs == []
    assert stats.generated_at.tzinfo is not None

    # The activity chart always covers the full window, zero-filled.
    assert len(stats.run_activity) == DEFAULT_WINDOW_DAYS
    assert [b.day for b in stats.run_activity] == sorted(b.day for b in stats.run_activity)
    assert stats.run_activity[-1].day == datetime.now(UTC).date()
    assert all(b.succeeded == b.failed == b.cancelled == 0 for b in stats.run_activity)


@pytest.mark.asyncio
async def test_active_runs_and_outcome_windows(db_session: AsyncSession):
    _make_run(db_session, status=RunStatus.PENDING)
    _make_run(db_session, status=RunStatus.RUNNING)
    _make_run(db_session, status=RunStatus.RUNNING)
    _make_run(db_session, status=RunStatus.WAITING_APPROVAL)

    # Terminal outcomes: two inside 24h, one only inside 7d, one outside both.
    _make_run(db_session, status=RunStatus.SUCCESS, finished_ago=timedelta(hours=1))
    _make_run(db_session, status=RunStatus.FAILED, finished_ago=timedelta(hours=2))
    _make_run(db_session, status=RunStatus.SUCCESS, finished_ago=timedelta(days=3))
    _make_run(db_session, status=RunStatus.CANCELLED, finished_ago=timedelta(days=10))
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert stats.active_runs.pending == 1
    assert stats.active_runs.running == 2
    assert stats.active_runs.paused == 0
    assert stats.active_runs.waiting_approval == 1
    assert stats.active_runs.total == 4

    assert stats.runs_24h.succeeded == 1
    assert stats.runs_24h.failed == 1
    assert stats.runs_24h.cancelled == 0
    assert stats.runs_24h.total == 2

    assert stats.runs_window.succeeded == 2
    assert stats.runs_window.failed == 1
    assert stats.runs_window.cancelled == 0
    assert stats.runs_window.total == 3

    # Day buckets sum to the runs finishing inside the chart window; assert
    # sums rather than specific days so the test is immune to UTC-midnight
    # proximity.
    assert sum(b.succeeded for b in stats.run_activity) == 2
    assert sum(b.failed for b in stats.run_activity) == 1
    assert sum(b.cancelled for b in stats.run_activity) == 0


@pytest.mark.asyncio
async def test_deleted_and_cross_org_runs_are_excluded(db_session: AsyncSession, second_org):
    _make_run(db_session, status=RunStatus.RUNNING, name="mine")
    _make_run(db_session, status=RunStatus.RUNNING, name="deleted", deleted=True)
    _make_run(
        db_session,
        status=RunStatus.RUNNING,
        name="other-org",
        org_id=second_org.id,
    )
    _make_run(
        db_session,
        status=RunStatus.SUCCESS,
        name="other-org-finished",
        finished_ago=timedelta(hours=1),
        org_id=second_org.id,
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert stats.active_runs.total == 1
    assert stats.runs_24h.total == 0
    assert [run.name for run in stats.recent_runs] == ["mine"]


@pytest.mark.asyncio
async def test_resource_counts_and_pending_approvals(db_session: AsyncSession):
    now = datetime.now(UTC)
    db_session.add(FlowDefinition(name="Flow A", definition_json={}, version=1))
    db_session.add(
        FlowDefinition(name="Flow deleted", definition_json={}, version=1, deleted_at=now)
    )
    site = Site(id=uuid4(), name="Site A")
    db_session.add(site)
    db_session.add(
        Device(
            name="dev-1",
            hostname="dev-1",
            mgmt_host="10.0.0.1",
            platform="ios-xe",
            site_id=site.id,
            access_config={},
        )
    )
    db_session.add(
        Schedule(
            name="active schedule",
            flow_name="Flow A",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            cron_expression="0 * * * *",
        )
    )
    db_session.add(
        Schedule(
            name="disabled schedule",
            flow_name="Flow A",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.DISABLED,
            cron_expression="0 * * * *",
        )
    )
    db_session.add(WebhookEndpoint(name="hook-on", path_token=uuid4().hex, enabled=True))
    db_session.add(WebhookEndpoint(name="hook-off", path_token=uuid4().hex, enabled=False))
    db_session.add(Secret(name="secret-1", folder="orgs/default/secrets/secret-1"))
    db_session.add(Variable(name="VAR_ONE", value="x"))
    db_session.add(Variable(name="VAR_GONE", value="y", deleted_at=now))
    db_session.add(GitRepository(name="repo-1", url="https://git.example.com/repo.git"))

    run = _make_run(db_session, status=RunStatus.WAITING_APPROVAL)
    await db_session.flush()
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="approve",
            title="Approve the thing",
            status=ApprovalStatus.PENDING,
        )
    )
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="approve-2",
            title="Already decided",
            status=ApprovalStatus.APPROVED,
        )
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert stats.resources.flows == 1
    assert stats.resources.devices == 1
    assert stats.resources.sites == 1
    assert stats.resources.schedules == 2
    assert stats.resources.schedules_active == 1
    assert stats.resources.webhooks == 2
    assert stats.resources.webhooks_enabled == 1
    assert stats.resources.secrets == 1
    assert stats.resources.variables == 1
    assert stats.resources.git_repositories == 1
    assert stats.pending_approvals == 1


@pytest.mark.asyncio
async def test_the_snapshot_reports_nothing_from_outside_the_organization(
    db_session: AsyncSession,
):
    """The worker fleet is deployment-wide and deliberately not on this response.

    It used to be, which put a figure every tenant could see and none could act
    on in front of every viewer. Registering workers must now change nothing
    here; the fleet belongs to GET /platform/health, whose audience owns it.
    """
    stale_after = get_settings().worker_heartbeat_stale_seconds
    now = datetime.now(UTC)
    db_session.add(WorkerHeartbeat(worker_id="w-live", host_task_queue="q-live", last_seen_at=now))
    db_session.add(
        WorkerHeartbeat(
            worker_id="w-old",
            host_task_queue="q-old",
            last_seen_at=now - timedelta(seconds=stale_after + 60),
        )
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert not hasattr(stats, "workers")
    assert "workers" not in stats.model_dump()


@pytest.mark.asyncio
async def test_recent_runs_are_newest_first_and_capped(db_session: AsyncSession):
    for index in range(RECENT_RUNS_LIMIT + 2):
        _make_run(
            db_session,
            status=RunStatus.SUCCESS,
            name=f"run-{index}",
            created_ago=timedelta(minutes=index),
            finished_ago=timedelta(minutes=index),
        )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert len(stats.recent_runs) == RECENT_RUNS_LIMIT
    assert stats.recent_runs[0].name == "run-0"
    assert [run.name for run in stats.recent_runs] == [
        f"run-{index}" for index in range(RECENT_RUNS_LIMIT)
    ]
    assert stats.recent_runs[0].flow_name == "Test Flow"
    assert stats.recent_runs[0].status is RunStatus.SUCCESS


@pytest.mark.asyncio
async def test_my_work_matches_the_callers_own_runs(db_session: AsyncSession):
    """Runs record the actor as username; schedule/webhook runs belong to nobody."""
    mine_active = _make_run(db_session, status=RunStatus.RUNNING, name="mine-active")
    mine_active.created_by = "alice"
    mine_failed = _make_run(
        db_session, status=RunStatus.FAILED, name="mine-failed", finished_ago=timedelta(hours=2)
    )
    mine_failed.created_by = "alice"
    # Same person, recorded by subject rather than username.
    by_sub = _make_run(db_session, status=RunStatus.RUNNING, name="mine-by-sub")
    by_sub.created_by = "sub-alice"
    theirs = _make_run(db_session, status=RunStatus.RUNNING, name="bob-active")
    theirs.created_by = "bob"
    automated = _make_run(db_session, status=RunStatus.RUNNING, name="webhook-run")
    automated.created_by = "webhook"
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert stats.my_work.active_runs == 2  # username match + subject match
    assert stats.my_work.failed_runs == 1
    assert {run.name for run in stats.my_work.recent_runs} == {
        "mine-active",
        "mine-failed",
        "mine-by-sub",
    }
    # The org-wide figures still count everyone's runs.
    assert stats.active_runs.total == 4


@pytest.mark.asyncio
async def test_pending_approvals_are_personal_only_for_approvers(db_session: AsyncSession):
    run = _make_run(db_session, status=RunStatus.WAITING_APPROVAL)
    await db_session.flush()
    db_session.add(
        ApprovalRequest(run_id=run.id, step_id="s1", title="Approve", status=ApprovalStatus.PENDING)
    )
    await db_session.commit()

    # DEFAULT_ORG_CTX is a platform admin, whose role expansion includes approver.
    approver_stats = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session
    )
    assert approver_stats.my_work.can_approve is True
    assert approver_stats.my_work.pending_approvals == 1

    viewer_ctx = OrgContext(
        org_id=DEFAULT_ORG_ID,
        org_slug="default",
        org_name="Default Organization",
        role="viewer",
        is_platform_admin=False,
    )
    viewer_stats = await get_dashboard_stats(org=viewer_ctx, principal=_principal(), db=db_session)
    assert viewer_stats.my_work.can_approve is False
    assert viewer_stats.my_work.pending_approvals == 0
    # The org-wide count is unchanged: it is not a personal figure.
    assert viewer_stats.pending_approvals == 1


@pytest.mark.asyncio
async def test_expiring_approvals_are_soonest_first_within_the_horizon(db_session: AsyncSession):
    run = _make_run(db_session, status=RunStatus.WAITING_APPROVAL, name="approval-run")
    await db_session.flush()
    now = datetime.now(UTC)
    # Deadline in ~1h: requested 1h ago with a 2h timeout.
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="soon",
            title="Expires soon",
            status=ApprovalStatus.PENDING,
            requested_at=now - timedelta(hours=1),
            timeout_seconds=int(timedelta(hours=2).total_seconds()),
        )
    )
    # Deadline in ~5h.
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="later",
            title="Expires later",
            status=ApprovalStatus.PENDING,
            requested_at=now - timedelta(hours=1),
            timeout_seconds=int(timedelta(hours=6).total_seconds()),
        )
    )
    # Beyond the 24h horizon.
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="far",
            title="Expires next week",
            status=ApprovalStatus.PENDING,
            requested_at=now,
            timeout_seconds=int(timedelta(days=7).total_seconds()),
        )
    )
    # No timeout at all: never expires, never listed.
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="none",
            title="No timeout",
            status=ApprovalStatus.PENDING,
            requested_at=now,
            timeout_seconds=None,
        )
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert [a.title for a in stats.expiring_approvals] == ["Expires soon", "Expires later"]
    first = stats.expiring_approvals[0]
    assert first.run_name == "approval-run"
    assert first.flow_name == "Test Flow"
    assert first.expires_at is not None
    assert first.expires_at > now


@pytest.mark.asyncio
async def test_approvals_whose_deadline_already_passed_are_not_expiring(
    db_session: AsyncSession,
):
    """ "Expiring soon" must not list things that expired hours ago.

    The horizon only ever had an upper bound, so a deadline in the past still
    satisfied "within the next 24 hours" and rendered as "expires 6 hours ago".
    That happens precisely when the approval_timeouts job is failing and has
    left the request pending — the moment this list most needs to be true.
    """
    run = _make_run(db_session, status=RunStatus.WAITING_APPROVAL, name="approval-run")
    await db_session.flush()
    now = datetime.now(UTC)
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="stale",
            title="Should have expired",
            status=ApprovalStatus.PENDING,
            requested_at=now - timedelta(hours=8),
            timeout_seconds=int(timedelta(hours=2).total_seconds()),
        )
    )
    db_session.add(
        ApprovalRequest(
            run_id=run.id,
            step_id="live",
            title="Still expiring",
            status=ApprovalStatus.PENDING,
            requested_at=now - timedelta(hours=1),
            timeout_seconds=int(timedelta(hours=2).total_seconds()),
        )
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert [a.title for a in stats.expiring_approvals] == ["Still expiring"]


@pytest.mark.asyncio
async def test_approvals_on_deleted_runs_are_not_listed(db_session: AsyncSession):
    """The row links to the run, and a soft-deleted run's page 404s."""
    live = _make_run(db_session, status=RunStatus.WAITING_APPROVAL, name="live-run")
    gone = _make_run(
        db_session, status=RunStatus.WAITING_APPROVAL, name="deleted-run", deleted=True
    )
    await db_session.flush()
    now = datetime.now(UTC)
    for run, step in ((live, "live"), (gone, "gone")):
        db_session.add(
            ApprovalRequest(
                run_id=run.id,
                step_id=step,
                title=f"Approve {step}",
                status=ApprovalStatus.PENDING,
                requested_at=now - timedelta(hours=1),
                timeout_seconds=int(timedelta(hours=2).total_seconds()),
            )
        )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert [a.run_name for a in stats.expiring_approvals] == ["live-run"]


@pytest.mark.asyncio
async def test_a_clock_skewed_run_never_reports_a_negative_duration(db_session: AsyncSession):
    """started_at comes from the worker, finished_at from the API process.

    A little skew between the two makes a fast run finish "before" it started.
    The percentiles are assigned onto an already-built model, which does not
    re-run the schema's ge=0 validator, so an unclamped negative would ship to
    the client and the chart would draw a median below the axis.
    """
    _make_run(
        db_session,
        status=RunStatus.SUCCESS,
        finished_ago=timedelta(hours=1),
        ran_for=timedelta(seconds=-2),
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    measured = [b for b in stats.run_activity if b.duration_p50_seconds is not None]
    assert measured, "the skewed run should still be measured, just not as a negative"
    assert all(b.duration_p50_seconds >= 0 for b in measured)
    assert all(b.duration_p95_seconds >= 0 for b in measured)


@pytest.mark.asyncio
async def test_upcoming_runs_lists_active_schedules_due_soon(db_session: AsyncSession):
    now = datetime.now(UTC)

    def _schedule(name: str, *, next_run_at, status=ScheduleStatus.ACTIVE, deleted=False):
        return Schedule(
            name=name,
            flow_name="Flow A",
            schedule_type=ScheduleType.RECURRING,
            status=status,
            cron_expression="0 * * * *",
            next_run_at=next_run_at,
            deleted_at=now if deleted else None,
        )

    db_session.add(_schedule("in-2h", next_run_at=now + timedelta(hours=2)))
    db_session.add(_schedule("in-30m", next_run_at=now + timedelta(minutes=30)))
    db_session.add(_schedule("beyond-horizon", next_run_at=now + timedelta(days=3)))
    db_session.add(_schedule("already-past", next_run_at=now - timedelta(hours=1)))
    db_session.add(
        _schedule("disabled", next_run_at=now + timedelta(hours=1), status=ScheduleStatus.DISABLED)
    )
    db_session.add(_schedule("deleted", next_run_at=now + timedelta(hours=1), deleted=True))
    db_session.add(_schedule("never-scheduled", next_run_at=None))
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert [s.name for s in stats.upcoming_runs] == ["in-30m", "in-2h"]
    assert stats.upcoming_runs[0].flow_name == "Flow A"


@pytest.mark.asyncio
async def test_window_days_drives_the_window_figures_and_chart(db_session: AsyncSession):
    _make_run(db_session, status=RunStatus.SUCCESS, finished_ago=timedelta(days=3))
    _make_run(db_session, status=RunStatus.SUCCESS, finished_ago=timedelta(days=20))
    await db_session.commit()

    week = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)
    assert week.window_days == DEFAULT_WINDOW_DAYS
    assert len(week.run_activity) == DEFAULT_WINDOW_DAYS
    assert week.runs_window.succeeded == 1

    month = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session, window_days=30
    )
    assert month.window_days == 30
    assert len(month.run_activity) == 30
    assert month.runs_window.succeeded == 2
    # The fixed 24h tile is unaffected by the selected window.
    assert month.runs_24h.succeeded == 0


@pytest.mark.asyncio
async def test_duration_percentiles_cover_successful_runs_only(db_session: AsyncSession):
    """p50/p95 describe work that completed, not work that died on startup."""
    finished = timedelta(hours=1)
    successes = [
        _make_run(
            db_session,
            status=RunStatus.SUCCESS,
            finished_ago=finished,
            ran_for=timedelta(seconds=seconds),
        )
        for seconds in (10, 20, 30, 40, 100)
    ]
    # A failure that died instantly would halve the median if it counted.
    _make_run(
        db_session,
        status=RunStatus.FAILED,
        finished_ago=finished,
        ran_for=timedelta(milliseconds=5),
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)
    # The runs finished an hour ago, which is yesterday's bucket right after
    # midnight UTC: look the day up from a persisted finish time, not from
    # a second reading of the clock.
    first_finished = successes[0].finished_at
    assert first_finished is not None
    today = next(b for b in stats.run_activity if b.day == first_finished.date())

    # percentile_cont interpolation over [10, 20, 30, 40, 100]:
    # p50 -> rank 2.0 -> 30; p95 -> rank 3.8 -> 40 + 0.8 * 60 = 88.
    assert today.duration_p50_seconds == pytest.approx(30.0, abs=0.5)
    assert today.duration_p95_seconds == pytest.approx(88.0, abs=0.5)


@pytest.mark.asyncio
async def test_days_without_successes_report_no_percentiles(db_session: AsyncSession):
    """A day nothing succeeded on has no duration to report, and says so."""
    _make_run(
        db_session,
        status=RunStatus.FAILED,
        finished_ago=timedelta(hours=1),
        ran_for=timedelta(seconds=5),
    )
    await db_session.commit()

    stats = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    assert all(b.duration_p50_seconds is None for b in stats.run_activity)
    assert all(b.duration_p95_seconds is None for b in stats.run_activity)


@pytest.mark.asyncio
async def test_org_aggregates_are_cached_but_personal_work_is_not(db_session: AsyncSession):
    """The cache must not serve one caller's personal work to another.

    Two principals hit the same organization and window inside the TTL. The
    organization-wide figures are expected to come from the cache; ``my_work``
    is scoped to the caller and has to be recomputed for each of them.
    """
    alice_run = _make_run(db_session, status=RunStatus.RUNNING, name="alice-run")
    alice_run.created_by = "alice"
    await db_session.commit()
    alice = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal("alice", "sub-alice"), db=db_session
    )

    # Bob owns nothing; the org still has Alice's run in flight.
    bob = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal("bob", "sub-bob"), db=db_session
    )

    assert alice.active_runs.total == 1
    assert bob.active_runs.total == 1
    assert alice.my_work.active_runs == 1
    assert bob.my_work.active_runs == 0
    assert [r.name for r in alice.my_work.recent_runs] == ["alice-run"]
    assert bob.my_work.recent_runs == []


@pytest.mark.asyncio
async def test_cached_snapshot_is_reused_within_the_ttl(db_session: AsyncSession):
    """A second call inside the TTL serves the first snapshot, timestamp included."""
    first = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    _make_run(db_session, status=RunStatus.RUNNING)
    await db_session.commit()
    second = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)

    # Still the cached zero, and generated_at reports when that was computed
    # rather than claiming the data is as fresh as the request.
    assert second.active_runs.total == 0
    assert second.generated_at == first.generated_at

    dashboard.reset_org_stats_cache()
    third = await get_dashboard_stats(org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session)
    assert third.active_runs.total == 1
    assert third.generated_at > first.generated_at


@pytest.mark.asyncio
async def test_cache_is_keyed_by_window(db_session: AsyncSession):
    """Different windows are different questions and must not share an entry."""
    _make_run(db_session, status=RunStatus.SUCCESS, finished_ago=timedelta(days=10))
    await db_session.commit()

    seven = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session, window_days=7
    )
    thirty = await get_dashboard_stats(
        org=DEFAULT_ORG_CTX, principal=_principal(), db=db_session, window_days=30
    )

    assert seven.runs_window.total == 0
    assert thirty.runs_window.total == 1
    assert len(seven.run_activity) == 7
    assert len(thirty.run_activity) == 30


def test_postgres_percentile_sql_is_well_formed():
    """Compile the PostgreSQL-only percentile branch, which no test DB can run.

    percentile_cont has no SQLite equivalent, so the SQL path that production
    actually takes is never executed by this suite — the fallback is. Without
    this, a typo or a misuse of within_group would ship untested and only fail
    against a real database. Asserting the compiled statement is the same
    approach the migration tests use for other PostgreSQL-only constructs.
    """
    from sqlalchemy.dialects import postgresql

    duration = dashboard._duration_seconds_expression("postgresql")
    day_expr = func.date(func.timezone("UTC", Run.finished_at))
    statement = dashboard._postgres_percentile_statement(
        day_expr, duration, (Run.status == RunStatus.SUCCESS,)
    )
    # literal_binds so the quantiles appear inline; otherwise they compile to
    # bind parameters whose generated names also contain "percentile_cont",
    # and these assertions would be matching parameter names, not SQL.
    sql = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )

    # Each quantile as an ordered-set aggregate over the duration expression.
    assert "percentile_cont(0.5) WITHIN GROUP (ORDER BY" in sql
    assert "percentile_cont(0.95) WITHIN GROUP (ORDER BY" in sql
    # Seconds, not Julian days: the unit the response documents.
    assert "EXTRACT(epoch FROM runs.finished_at - runs.started_at)" in sql
    assert "julianday" not in sql
    assert "GROUP BY" in sql


def test_duration_expression_reports_seconds_on_both_dialects():
    """Both dialect forms measure the same quantity in the same unit.

    runs._duration_sort_expression cannot be reused here precisely because it
    does not hold this property: epoch seconds on PostgreSQL, Julian days on
    SQLite. That is invisible when ordering and wrong when reporting.
    """
    from sqlalchemy.dialects import postgresql, sqlite

    literal = {"literal_binds": True}
    pg = str(
        dashboard._duration_seconds_expression("postgresql").compile(
            dialect=postgresql.dialect(), compile_kwargs=literal
        )
    )
    lite = str(
        dashboard._duration_seconds_expression("sqlite").compile(
            dialect=sqlite.dialect(), compile_kwargs=literal
        )
    )

    assert "EXTRACT(epoch FROM" in pg
    # Julian days scaled by 86400 so both dialects report seconds.
    assert "julianday" in lite
    assert "86400" in lite
