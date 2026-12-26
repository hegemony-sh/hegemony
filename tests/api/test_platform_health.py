# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the deployment-wide platform health endpoint."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.org_scope import classify_route
from apps.api.auth.permissions import lookup_permission
from apps.api.models import (
    InventoryProviderConfig,
    Organization,
    Run,
    SecretBackend,
    WorkerHeartbeat,
)
from apps.api.routers import dashboard
from apps.api.routers.dashboard import get_platform_health
from apps.api.schemas import PlatformSubsystem
from apps.api.services import connection_checks, secret_clients
from apps.api.services.worker_build import api_handler_ids
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus
from packages.core.settings import get_settings
from packages.core.version import get_build_info
from tests.tenancy_helpers import org_context_vars

# The fixture below stubs the probe; its own tests call the real one.
_PROBE_SECRET_BACKENDS = dashboard._probe_secret_backends


class _FakeStats:
    def __init__(self, backlog: int, age_seconds: float):
        self.approximate_backlog_count = backlog
        self.approximate_backlog_age = SimpleNamespace(
            ToTimedelta=lambda: timedelta(seconds=age_seconds)
        )


class _FakeDescribeResponse:
    def __init__(self, backlog: int, age_seconds: float, pollers: int):
        self.stats = _FakeStats(backlog, age_seconds)
        self.pollers = [object()] * pollers

    def HasField(self, name: str) -> bool:  # noqa: N802 - protobuf API shape
        return name == "stats"


class _FakeTemporal:
    """Stand-in for the pre-warmed Temporal client on app.state."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        backlog: int = 0,
        queue_ok: bool = True,
        backlog_age_seconds: float = 12.5,
    ):
        self.service_client = SimpleNamespace(check_health=self._check)
        self.workflow_service = SimpleNamespace(describe_task_queue=self._describe)
        self._healthy = healthy
        self._backlog = backlog
        self._queue_ok = queue_ok
        self._backlog_age_seconds = backlog_age_seconds

    async def _check(self) -> bool:
        if not self._healthy:
            raise RuntimeError("temporal unreachable")
        return True

    async def _describe(self, request, timeout=None):
        if not self._queue_ok:
            raise RuntimeError("describe failed")
        return _FakeDescribeResponse(self._backlog, self._backlog_age_seconds, pollers=2)


@pytest.fixture(autouse=True)
def _isolate_probe_cache(monkeypatch):
    """Keep probes hermetic and out of each other's cache.

    The endpoint caches its out-of-process probes for 30s and shares them
    across callers; without a per-test reset one test's Temporal outage would
    leak into the next. Vault and object storage have no test doubles here,
    so they are stubbed healthy and asserted separately.
    """
    dashboard.reset_probe_cache()
    monkeypatch.setattr(connection_checks, "_secret_check_executor", None)
    monkeypatch.setattr(connection_checks, "_secret_checks_running", {})
    monkeypatch.setattr(dashboard, "_probe_secret_backends", _healthy_probe, raising=True)
    monkeypatch.setattr(dashboard, "_probe_object_storage", _healthy_probe, raising=True)
    yield
    dashboard.reset_probe_cache()


def _in_step() -> dict[str, object]:
    """What a worker of this API's own build reports: nothing to flag."""
    build = get_build_info()
    return {
        "version": build.version,
        "build_commit": build.commit,
        "handlers_json": sorted(api_handler_ids()),
    }


async def _healthy_probe(*args, **kwargs) -> PlatformSubsystem:
    return PlatformSubsystem(status="healthy")


def _request(temporal_client: object | None) -> SimpleNamespace:
    """Minimal stand-in for the Request the handler reads app.state from."""
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(**({"temporal_client": temporal_client})))
    )


def _make_run(db: AsyncSession, *, status: RunStatus, org_id, finished_ago=None) -> Run:
    now = datetime.now(UTC)
    run = Run(
        id=uuid4(),
        name=f"run-{uuid4().hex[:6]}",
        flow_version=1,
        flow_name="Test Flow",
        workflow_id=f"wf-{uuid4().hex[:12]}",
        status=status,
        created_at=now,
        finished_at=(now - finished_ago) if finished_ago is not None else None,
    )
    run.org_id = org_id
    db.add(run)
    return run


@pytest.mark.asyncio
async def test_route_is_platform_classified_and_admin_only():
    """An org-classified route would let an ORG admin read cross-tenant counts."""
    assert classify_route("/platform/health") == "platform"
    rule = lookup_permission("GET", "/platform/health")
    assert rule is not None
    assert rule.policy == "roles"
    assert rule.required_roles == frozenset({"admin"})


@pytest.mark.asyncio
async def test_healthy_deployment_snapshot(db_session: AsyncSession):
    db_session.add(
        WorkerHeartbeat(
            **_in_step(),
            worker_id="w-live",
            host_task_queue="q-live",
            assigned_runs=3,
            last_seen_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.subsystems.database.status == "healthy"
    assert health.subsystems.temporal.status == "healthy"
    assert health.subsystems.temporal.detail is None
    assert health.workers.online == 1
    assert health.workers.stale == 0
    assert health.workers.total == 1
    assert health.workers.assigned_runs == 3
    assert health.organizations.total == 1
    assert health.organizations.active == 1
    assert health.status == "healthy"
    assert health.generated_at.tzinfo is not None


@pytest.mark.asyncio
async def test_unreachable_temporal_is_unhealthy(db_session: AsyncSession):
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w-live", host_task_queue="q", last_seen_at=datetime.now(UTC)
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal(healthy=False)), _principal=None, db=db_session
    )

    assert health.subsystems.temporal.status == "unhealthy"
    assert "temporal unreachable" in (health.subsystems.temporal.detail or "")
    assert health.status == "unhealthy"


@pytest.mark.asyncio
async def test_missing_temporal_client_is_reported_not_reconnected(db_session: AsyncSession):
    health = await get_platform_health(request=_request(None), _principal=None, db=db_session)

    assert health.subsystems.temporal.status == "unhealthy"
    assert health.subsystems.temporal.detail == "Temporal client not initialized"
    assert health.status == "unhealthy"


@pytest.mark.asyncio
async def test_no_online_workers_degrades_status(db_session: AsyncSession):
    stale_after = get_settings().worker_heartbeat_stale_seconds
    db_session.add(
        WorkerHeartbeat(
            **_in_step(),
            worker_id="w-old",
            host_task_queue="q",
            assigned_runs=5,
            last_seen_at=datetime.now(UTC) - timedelta(seconds=stale_after + 60),
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.online == 0
    assert health.workers.stale == 1
    # Assigned runs count only online workers: a stale worker's pins are not
    # a live load signal.
    assert health.workers.assigned_runs == 0
    # Workers existed and went away: that is a real degradation.
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_maintenance_registry_rollup(db_session: AsyncSession):
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w", host_task_queue="q", last_seen_at=datetime.now(UTC)
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    m = health.maintenance
    assert m.total > 0
    buckets = m.healthy + m.running + m.failed + m.overdue + m.stale_running + m.disabled
    assert buckets + m.never_run == m.total
    # On a fresh deployment every job is either never-run or disabled by
    # configuration, and neither state is "attention": nothing is broken yet.
    assert m.never_run + m.disabled == m.total
    assert m.never_run > 0
    assert m.attention == []
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_run_load_spans_every_organization(db_session: AsyncSession, second_org):
    """The cross-org rollup must escape the session tenancy guard."""
    _make_run(db_session, status=RunStatus.RUNNING, org_id=DEFAULT_ORG_ID)
    _make_run(db_session, status=RunStatus.RUNNING, org_id=second_org.id)
    _make_run(
        db_session,
        status=RunStatus.SUCCESS,
        org_id=second_org.id,
        finished_ago=timedelta(hours=1),
    )
    _make_run(
        db_session,
        status=RunStatus.FAILED,
        org_id=DEFAULT_ORG_ID,
        finished_ago=timedelta(hours=2),
    )
    # Outside the 24h window: counted nowhere.
    _make_run(
        db_session,
        status=RunStatus.FAILED,
        org_id=second_org.id,
        finished_ago=timedelta(days=3),
    )
    db_session.add(Organization(id=uuid4(), slug="org-c", name="Org C", is_active=False))
    await db_session.commit()

    # Act as the default org, exactly as a request would: the guard is armed.
    with org_context_vars(DEFAULT_ORG_ID):
        health = await get_platform_health(
            request=_request(_FakeTemporal()), _principal=None, db=db_session
        )

    assert health.runs.active_runs == 2
    assert health.runs.succeeded_24h == 1
    assert health.runs.failed_24h == 1
    assert health.organizations.total == 3
    assert health.organizations.active == 2


@pytest.mark.asyncio
async def test_tenancy_scope_is_restored_after_the_cross_org_read(db_session: AsyncSession):
    """The UNSCOPED escape must not leak past the handler."""
    from apps.api.tenancy import current_org_id

    with org_context_vars(DEFAULT_ORG_ID):
        await get_platform_health(request=_request(_FakeTemporal()), _principal=None, db=db_session)
        assert current_org_id.get() == DEFAULT_ORG_ID


@pytest.mark.asyncio
async def test_empty_deployment_is_not_degraded_for_having_no_workers(db_session: AsyncSession):
    """A deployment nobody has deployed a worker to is unused, not broken."""
    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.total == 0
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_task_queue_backlog_is_reported(db_session: AsyncSession):
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w", host_task_queue="q", last_seen_at=datetime.now(UTC)
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal(backlog=7)), _principal=None, db=db_session
    )

    queue = health.task_queue
    assert queue.reachable is True
    assert queue.name == get_settings().temporal_task_queue
    # Workflow and activity queues are described separately and both counted.
    assert queue.workflow_backlog == 7
    assert queue.activity_backlog == 7
    assert queue.oldest_backlog_seconds == 12.5
    assert queue.workflow_pollers == 2
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_unreachable_task_queue_degrades_without_failing_the_snapshot(
    db_session: AsyncSession,
):
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w", host_task_queue="q", last_seen_at=datetime.now(UTC)
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal(queue_ok=False)), _principal=None, db=db_session
    )

    assert health.task_queue.reachable is False
    assert health.task_queue.workflow_backlog == 0
    # Temporal itself still answers its health check, so this is degraded, not down.
    assert health.subsystems.temporal.status == "healthy"
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_unhealthy_secret_backend_makes_the_platform_unhealthy(
    db_session: AsyncSession, monkeypatch
):
    async def _failing(*args, **kwargs):
        return PlatformSubsystem(status="unhealthy", detail="vault_internal: connection refused")

    monkeypatch.setattr(dashboard, "_probe_secret_backends", _failing, raising=True)

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.subsystems.secrets.status == "unhealthy"
    # Every run that resolves a secret fails while this is down.
    assert health.status == "unhealthy"


class _BlockingClient:
    """A backend whose self-test runs until ``release`` is set."""

    def __init__(self, release: threading.Event):
        self.release = release
        self.tests = 0

    def test(self) -> None:
        self.tests += 1
        assert self.release.wait(10)


@pytest.fixture
def secret_probe(monkeypatch, db_session: AsyncSession):
    """Run the real probe over one enabled backend per given client."""

    async def run(*clients: object) -> PlatformSubsystem:
        by_tag = {f"backend{i}": client for i, client in enumerate(clients)}
        stored = set((await db_session.execute(select(SecretBackend.tag))).scalars())
        for tag in by_tag.keys() - stored:
            db_session.add(
                SecretBackend(
                    id=uuid4(), tag=tag, scheme=tag, name=tag, type="vault", enabled=True, config={}
                )
            )
        await db_session.commit()

        async def builder(_db, backend):
            return lambda: by_tag[backend.tag]

        monkeypatch.setattr(secret_clients, "backend_client_builder", builder)
        return await _PROBE_SECRET_BACKENDS(db_session)

    return run


@pytest.mark.asyncio
async def test_a_backend_does_not_time_out_waiting_for_the_others(secret_probe, monkeypatch):
    """Six backends that need each other's checks to run at once: no queueing."""
    monkeypatch.setattr(dashboard, "SECRET_PROBE_TIMEOUT_SECONDS", 2.0)
    together = threading.Barrier(6, timeout=5)
    outcome = await secret_probe(*[SimpleNamespace(test=together.wait) for _ in range(6)])
    assert outcome == PlatformSubsystem(status="healthy")


@pytest.mark.asyncio
async def test_a_hung_backend_holds_one_thread_however_often_it_is_probed(
    secret_probe, monkeypatch
):
    monkeypatch.setattr(dashboard, "SECRET_PROBE_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()
    hung = _BlockingClient(release)
    try:
        for _ in range(3):
            outcome = await secret_probe(hung)
            assert (outcome.status, outcome.detail) == ("unhealthy", "backend0: timed out")
        assert hung.tests == 1
        # A client built from a corrected config is not held up by the old one.
        fixed = _BlockingClient(release=threading.Event())
        fixed.release.set()
        monkeypatch.setattr(dashboard, "SECRET_PROBE_TIMEOUT_SECONDS", 2.0)
        assert (await secret_probe(fixed)).status == "healthy"
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_client_is_let_go_when_its_check_ends(secret_probe, monkeypatch):
    """A deleted backend is never probed again, so nothing else would drop its client."""
    release = threading.Event()
    slow = _BlockingClient(release)
    monkeypatch.setattr(dashboard, "SECRET_PROBE_TIMEOUT_SECONDS", 0.05)
    assert (await secret_probe(slow)).status == "unhealthy"
    ((_client, check),) = connection_checks._secret_checks_running.values()

    # The replaced check ends while the newer one runs, which must stay known.
    newer = _BlockingClient(threading.Event())
    assert (await secret_probe(newer)).status == "unhealthy"
    release.set()
    check.result(5)
    ((client, newer_check),) = connection_checks._secret_checks_running.values()
    assert client is newer

    newer.release.set()
    newer_check.result(5)
    for _ in range(100):
        if not connection_checks._secret_checks_running:
            break
        await asyncio.sleep(0.01)
    assert connection_checks._secret_checks_running == {}


@pytest.mark.asyncio
async def test_the_probe_prefers_a_plugins_light_health_check(secret_probe):
    def full_test() -> None:
        raise AssertionError("test() restarts the client real reads use")

    light = SimpleNamespace(test=full_test, check_health=lambda: None)
    assert (await secret_probe(light)).status == "healthy"


@pytest.mark.asyncio
async def test_inventory_sync_rollup_spans_organizations(db_session: AsyncSession, second_org):
    now = datetime.now(UTC)

    def _provider(config_id: str, *, org_id, status, next_sync_at=None, enabled=True):
        provider = InventoryProviderConfig(
            id=config_id,
            provider_type="netbox",
            name=config_id,
            enabled=enabled,
            config={},
            last_sync_status=status,
            next_sync_at=next_sync_at,
        )
        provider.org_id = org_id
        return provider

    db_session.add(_provider("p-ok", org_id=DEFAULT_ORG_ID, status="ok"))
    db_session.add(
        _provider(
            "p-error",
            org_id=second_org.id,
            status="error",
            next_sync_at=now - timedelta(minutes=5),
        )
    )
    db_session.add(_provider("p-new", org_id=second_org.id, status=None))
    db_session.add(_provider("p-off", org_id=DEFAULT_ORG_ID, status="error", enabled=False))
    await db_session.commit()

    with org_context_vars(DEFAULT_ORG_ID):
        health = await get_platform_health(
            request=_request(_FakeTemporal()), _principal=None, db=db_session
        )

    sync = health.inventory_sync
    assert sync.total == 3  # the disabled provider is not counted
    assert sync.ok == 1
    assert sync.failing == 1
    assert sync.never_synced == 1
    assert sync.overdue == 1
    # A failing provider sync is a degradation, not an outage.
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_org_usage_lists_busiest_organizations_first(db_session: AsyncSession, second_org):
    _make_run(db_session, status=RunStatus.RUNNING, org_id=second_org.id)
    _make_run(db_session, status=RunStatus.RUNNING, org_id=second_org.id)
    _make_run(db_session, status=RunStatus.RUNNING, org_id=DEFAULT_ORG_ID)
    _make_run(
        db_session,
        status=RunStatus.FAILED,
        org_id=DEFAULT_ORG_ID,
        finished_ago=timedelta(hours=1),
    )
    await db_session.commit()

    with org_context_vars(DEFAULT_ORG_ID):
        health = await get_platform_health(
            request=_request(_FakeTemporal()), _principal=None, db=db_session
        )

    usage = health.organizations_usage
    assert [entry.slug for entry in usage[:2]] == [second_org.slug, "default"]
    assert usage[0].active_runs == 2
    assert usage[1].active_runs == 1
    assert usage[1].failed_24h == 1


@pytest.mark.asyncio
async def test_external_probes_are_cached_between_calls(db_session: AsyncSession, monkeypatch):
    """Every open admin tab polls this; the external probes must not."""
    calls = 0

    async def _counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return PlatformSubsystem(status="healthy")

    monkeypatch.setattr(dashboard, "_probe_object_storage", _counting, raising=True)

    request = _request(_FakeTemporal())
    await get_platform_health(request=request, _principal=None, db=db_session)
    await get_platform_health(request=request, _principal=None, db=db_session)
    assert calls == 1

    dashboard.reset_probe_cache()
    await get_platform_health(request=request, _principal=None, db=db_session)
    assert calls == 2


@pytest.mark.asyncio
async def test_a_long_stalled_queue_degrades_the_deployment(db_session: AsyncSession):
    """Backlog age, not depth, is what separates busy from stuck."""
    health = await get_platform_health(
        request=_request(
            _FakeTemporal(
                backlog=3,
                backlog_age_seconds=dashboard.TASK_QUEUE_STALLED_SECONDS + 1,
            )
        ),
        _principal=None,
        db=db_session,
    )

    assert health.task_queue.reachable is True
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_a_deep_but_moving_queue_stays_healthy(db_session: AsyncSession):
    """A large backlog being worked through promptly is not an incident."""
    health = await get_platform_health(
        request=_request(_FakeTemporal(backlog=500, backlog_age_seconds=1.0)),
        _principal=None,
        db=db_session,
    )

    assert health.task_queue.workflow_backlog == 500
    assert health.status == "healthy"


@pytest.mark.asyncio
async def test_a_worker_on_another_build_degrades_the_deployment(db_session: AsyncSession):
    """One worker upgraded, one left behind: the one left behind is named."""
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w-new", host_task_queue="q1", last_seen_at=datetime.now(UTC)
        )
    )
    db_session.add(
        WorkerHeartbeat(
            **{**_in_step(), "version": "0.0.0-older"},
            worker_id="w-old",
            host_task_queue="q2",
            last_seen_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.online == 2
    assert health.workers.out_of_step == ["w-old"]
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_a_worker_missing_a_handler_is_out_of_step(db_session: AsyncSession):
    carried = sorted(api_handler_ids())[1:]
    db_session.add(
        WorkerHeartbeat(
            **{**_in_step(), "handlers_json": carried},
            worker_id="w-thin",
            host_task_queue="q",
            last_seen_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.out_of_step == ["w-thin"]
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_a_worker_that_reports_no_build_is_out_of_step(db_session: AsyncSession):
    """A worker from before it could report: not known to match, so flagged."""
    db_session.add(
        WorkerHeartbeat(worker_id="w-silent", host_task_queue="q", last_seen_at=datetime.now(UTC))
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.out_of_step == ["w-silent"]
    assert health.status == "degraded"


@pytest.mark.asyncio
async def test_a_stale_worker_is_not_also_counted_out_of_step(db_session: AsyncSession):
    """It is already counted as stale, and it runs no steps now."""
    stale_after = get_settings().worker_heartbeat_stale_seconds
    db_session.add(
        WorkerHeartbeat(
            **_in_step(), worker_id="w-live", host_task_queue="q1", last_seen_at=datetime.now(UTC)
        )
    )
    db_session.add(
        WorkerHeartbeat(
            worker_id="w-gone",
            host_task_queue="q2",
            last_seen_at=datetime.now(UTC) - timedelta(seconds=stale_after + 60),
        )
    )
    await db_session.commit()

    health = await get_platform_health(
        request=_request(_FakeTemporal()), _principal=None, db=db_session
    )

    assert health.workers.stale == 1
    assert health.workers.out_of_step == []
    assert health.status == "healthy"
