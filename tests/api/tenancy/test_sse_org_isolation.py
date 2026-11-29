# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SSE run-event / monitor streams must not leak across organizations.

These endpoints use custom ticket auth and sit outside the middleware's org
net, so they authorize the ticket holder against the run's org explicitly
(platform admin or member) before streaming. Cross-org access reads as 404.
"""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi import HTTPException

import apps.api.routers.bff_runs as bff_runs
import apps.api.routers.monitors as monitors_router
from apps.api.auth.principal import Principal
from apps.api.models import OrgMembership, Run, User
from packages.core.enums import RunStatus


def _member_principal(sub: str) -> Principal:
    # Organization roles live in the database, not in Keycloak realm roles.
    return Principal(
        sub=sub,
        username="viewer",
        email=None,
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


async def _run_in(db_session, org_id, name):
    run = Run(
        id=uuid4(),
        name=name,
        flow_name=name,
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        org_id=org_id,
    )
    db_session.add(run)
    await db_session.commit()
    return run


@pytest.fixture
def _patch_session(db_session, monkeypatch):
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(bff_runs, "async_session_factory", fake_factory)
    monkeypatch.setattr(monitors_router, "async_session_factory", fake_factory)
    return fake_factory


class TestRunEventsStreamOrgAuth:
    @pytest.mark.asyncio
    async def test_non_member_cannot_stream_cross_org_run(
        self, db_session, default_org, second_org, _patch_session
    ):
        # Member of default org only; run lives in org B.
        user = User(sub="kc-viewer", username="viewer", is_active=True)
        db_session.add(user)
        await db_session.flush()
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer"))
        run_b = await _run_in(db_session, second_org.id, "b-run")

        with pytest.raises(HTTPException) as exc:
            await bff_runs.stream_run_events(
                run_id=run_b.id, principal=_member_principal("kc-viewer")
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_member_can_stream_own_org_run(self, db_session, default_org, _patch_session):
        user = User(sub="kc-viewer2", username="viewer2", is_active=True)
        db_session.add(user)
        await db_session.flush()
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer"))
        run_a = await _run_in(db_session, default_org.id, "a-run")

        # Returns a StreamingResponse (no raise) — authorization passed.
        resp = await bff_runs.stream_run_events(
            run_id=run_a.id, principal=_member_principal("kc-viewer2")
        )
        assert resp.status_code == 200


class TestMonitorStreamOrgAuth:
    @pytest.mark.asyncio
    async def test_non_member_cannot_stream_cross_org_monitors(
        self, db_session, default_org, second_org, _patch_session
    ):
        user = User(sub="kc-v3", username="v3", is_active=True)
        db_session.add(user)
        await db_session.flush()
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer"))
        run_b = await _run_in(db_session, second_org.id, "b-run2")

        with pytest.raises(HTTPException) as exc:
            await monitors_router.stream_monitor_samples(
                run_id=run_b.id, principal=_member_principal("kc-v3")
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_database_member_can_stream_own_org_monitors(
        self, db_session, default_org, _patch_session
    ):
        user = User(sub="kc-v4", username="v4", is_active=True)
        db_session.add(user)
        await db_session.flush()
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer"))
        run_a = await _run_in(db_session, default_org.id, "a-run2")

        resp = await monitors_router.stream_monitor_samples(
            run_id=run_a.id,
            principal=_member_principal("kc-v4"),
        )
        assert resp.status_code == 200


async def _shared_org(db_session):
    from apps.api.models import Organization

    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


class TestSharedOrgStreamFallback:
    """A consumer org can stream a shared-org run it already sees on REST.

    The interactive REST surfaces admit shared-org rows via ``org_read_filter``;
    the ticket-auth SSE streams must match so watching a shared run live does
    not 404. Membership in *any* org is enough, mirroring the read fallback.
    """

    @pytest.mark.asyncio
    async def test_consumer_member_can_stream_shared_run(
        self, db_session, default_org, _patch_session
    ):
        shared = await _shared_org(db_session)
        # Member of the consumer (default) org only — not the shared org.
        user = User(sub="kc-consumer", username="consumer", is_active=True)
        db_session.add(user)
        await db_session.flush()
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer"))
        shared_run = await _run_in(db_session, shared.id, "shared-run")

        resp = await bff_runs.stream_run_events(
            run_id=shared_run.id, principal=_member_principal("kc-consumer")
        )
        assert resp.status_code == 200

        resp2 = await monitors_router.stream_monitor_samples(
            run_id=shared_run.id, principal=_member_principal("kc-consumer")
        )
        assert resp2.status_code == 200

    @pytest.mark.asyncio
    async def test_non_member_of_any_org_cannot_stream_shared_run(self, db_session, _patch_session):
        shared = await _shared_org(db_session)
        # A user with no memberships anywhere gets no fallback.
        user = User(sub="kc-orphan", username="orphan", is_active=True)
        db_session.add(user)
        await db_session.flush()
        shared_run = await _run_in(db_session, shared.id, "shared-run2")

        with pytest.raises(HTTPException) as exc:
            await bff_runs.stream_run_events(
                run_id=shared_run.id, principal=_member_principal("kc-orphan")
            )
        assert exc.value.status_code == 404
