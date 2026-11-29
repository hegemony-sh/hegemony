# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cross-org isolation for run children reached by run_id.

``run_events``, monitors/samples, and ``approval_requests`` are read through
the ``/runs`` surface by ``run_id``. The event and monitor tables carry no
``org_id`` (derived scope), so handlers must resolve the run in the active
org first; the approval-decision handler must org-filter its initial lookup so
its idempotent early return cannot disclose another org's approval. These
direct-handler tests assert a foreign org's children read as 404.
"""

from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, Run, RunEvent
from apps.api.routers.monitors import get_monitor, get_monitor_samples, list_run_monitors
from apps.api.routers.runs import list_run_events, submit_approval_decision
from apps.api.schemas import ApprovalDecisionRequest
from packages.core import RunStatus
from packages.core.enums import ApprovalStatus, EventKind
from tests.tenancy_helpers import org_ctx


def _principal(sub: str = "mallory") -> Principal:
    return Principal(
        sub=sub,
        username=sub,
        email=None,
        realm_roles=["operator"],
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
    await db_session.flush()
    return run


class TestRunEventsOrgIsolation:
    @pytest.mark.asyncio
    async def test_cross_org_run_events_are_not_found(self, db_session, default_org, second_org):
        run = await _run_in(db_session, default_org.id, "owned")
        db_session.add(
            RunEvent(id=uuid4(), run_id=run.id, seq=1, kind=EventKind.LOG, message="e", attrs={})
        )
        await db_session.commit()

        # A member of the *other* org must not read this run's events.
        with pytest.raises(HTTPException) as exc:
            await list_run_events(run_id=run.id, org=org_ctx(second_org), db=db_session)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_same_org_run_events_are_returned(self, db_session, default_org):
        run = await _run_in(db_session, default_org.id, "owned")
        db_session.add(
            RunEvent(id=uuid4(), run_id=run.id, seq=1, kind=EventKind.LOG, message="e", attrs={})
        )
        await db_session.commit()

        result = await list_run_events(
            run_id=run.id, org=org_ctx(default_org), limit=50, db=db_session
        )
        assert len(result.events) == 1


class TestMonitorOrgIsolation:
    @pytest.mark.asyncio
    async def test_cross_org_monitor_children_are_not_found(
        self, db_session, default_org, second_org
    ):
        run = await _run_in(db_session, default_org.id, "monitored")
        other_org = org_ctx(second_org)

        with pytest.raises(HTTPException) as exc:
            await list_run_monitors(run_id=run.id, org=other_org, db=db_session)
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc:
            await get_monitor(
                run_id=run.id,
                monitor_id="latency",
                org=other_org,
                db=db_session,
            )
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc:
            await get_monitor_samples(
                run_id=run.id,
                monitor_id="latency",
                org=other_org,
                db=db_session,
            )
        assert exc.value.status_code == 404


class TestApprovalDecisionOrgIsolation:
    async def _approval_in(self, db_session, run, status):
        approval = ApprovalRequest(
            id=uuid4(),
            run_id=run.id,
            step_id="gate",
            title="Approve?",
            status=status,
            org_id=run.org_id,
        )
        db_session.add(approval)
        await db_session.commit()
        return approval

    @pytest.mark.asyncio
    async def test_cross_org_pending_approval_is_not_found(
        self, db_session, default_org, second_org
    ):
        run = await _run_in(db_session, default_org.id, "owned")
        approval = await self._approval_in(db_session, run, ApprovalStatus.PENDING)

        with pytest.raises(HTTPException) as exc:
            await submit_approval_decision(
                run_id=run.id,
                approval_id=approval.id,
                request=ApprovalDecisionRequest(decision="approve"),
                principal=_principal(),
                org=org_ctx(second_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_cross_org_decided_approval_does_not_leak_via_the_conflict_answer(
        self, db_session, default_org, second_org
    ):
        # A non-pending approval gets a 409 that names its current status;
        # that path must still be org-scoped so it cannot disclose the record.
        run = await _run_in(db_session, default_org.id, "owned")
        approval = await self._approval_in(db_session, run, ApprovalStatus.APPROVED)

        with pytest.raises(HTTPException) as exc:
            await submit_approval_decision(
                run_id=run.id,
                approval_id=approval.id,
                request=ApprovalDecisionRequest(decision="approve"),
                principal=_principal(),
                org=org_ctx(second_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )
        assert exc.value.status_code == 404
