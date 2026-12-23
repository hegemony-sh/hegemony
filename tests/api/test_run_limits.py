# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for per-flow run admission limits.

Covers the three authored limits (concurrency, rolling-window rate, cooldown),
the exemptions that keep them safe (nested child runs, other organizations),
and the parsing rules that make an un-limited or malformed definition inert.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run
from apps.api.services.run_limits import enforce_run_limits, parse_run_limits
from packages.core import RunStatus


def _definition(**limits: int) -> dict:
    return {"schema_version": 2, "graph": {"nodes": [], "edges": []}, "run_limits": limits}


async def _make_flow(db_session: AsyncSession, org_id) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"Limited Flow {uuid4().hex[:6]}",
        definition_json={"graph": {"nodes": [], "edges": []}},
        org_id=org_id,
    )
    db_session.add(flow)
    await db_session.commit()
    return flow


async def _add_run(
    db_session: AsyncSession,
    flow: FlowDefinition,
    org_id,
    *,
    status: RunStatus = RunStatus.RUNNING,
    created_at: datetime | None = None,
    parent_run_id=None,
) -> Run:
    run = Run(
        id=uuid4(),
        name="run",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
        org_id=org_id,
        parent_run_id=parent_run_id,
    )
    if created_at is not None:
        run.created_at = created_at
    db_session.add(run)
    await db_session.commit()
    return run


# ── Parsing ───────────────────────────────────────────────────────────────────


def test_parse_run_limits_treats_absent_and_all_zero_as_unlimited():
    assert parse_run_limits(None) is None
    assert parse_run_limits({}) is None
    assert parse_run_limits({"run_limits": {}}) is None
    # window_seconds alone does nothing without a rate limit to scale.
    assert parse_run_limits(_definition(window_seconds=60)) is None


def test_parse_run_limits_ignores_malformed_config():
    """A broken limit must not make the flow unrunnable."""
    assert parse_run_limits({"run_limits": "nonsense"}) is None
    assert parse_run_limits({"run_limits": {"max_concurrent_runs": -5}}) is None


def test_parse_run_limits_reads_authored_values():
    limits = parse_run_limits(_definition(max_concurrent_runs=2, cooldown_seconds=30))
    assert limits is not None
    assert limits.max_concurrent_runs == 2
    assert limits.cooldown_seconds == 30
    assert limits.window_seconds == 3600  # default


# ── Concurrency ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrency_limit_rejects_once_slots_are_full(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    definition = _definition(max_concurrent_runs=2)

    await _add_run(db_session, flow, default_org.id, status=RunStatus.RUNNING)
    # One slot left — still admitted.
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=default_org.id, definition=definition
    )

    await _add_run(db_session, flow, default_org.id, status=RunStatus.PENDING)
    with pytest.raises(HTTPException) as exc:
        await enforce_run_limits(
            db_session, flow_id=flow.id, org_id=default_org.id, definition=definition
        )
    assert exc.value.status_code == 429
    assert "concurrent" in str(exc.value.detail)
    # Nobody knows when a run will finish, so no wait is promised.
    assert exc.value.headers is None


@pytest.mark.asyncio
async def test_finished_runs_release_their_slot(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    definition = _definition(max_concurrent_runs=1)

    finished = await _add_run(db_session, flow, default_org.id, status=RunStatus.SUCCESS)
    assert finished.status == RunStatus.SUCCESS
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=default_org.id, definition=definition
    )


@pytest.mark.asyncio
async def test_runs_awaiting_approval_still_hold_a_slot(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    await _add_run(db_session, flow, default_org.id, status=RunStatus.WAITING_APPROVAL)

    with pytest.raises(HTTPException) as exc:
        await enforce_run_limits(
            db_session,
            flow_id=flow.id,
            org_id=default_org.id,
            definition=_definition(max_concurrent_runs=1),
        )
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_child_runs_are_exempt_and_uncounted(db_session: AsyncSession, default_org):
    """A fan-out flow must not deadlock against its own concurrency limit."""
    flow = await _make_flow(db_session, default_org.id)
    definition = _definition(max_concurrent_runs=1)
    parent = await _add_run(db_session, flow, default_org.id, status=RunStatus.RUNNING)

    # The child itself bypasses the check...
    await enforce_run_limits(
        db_session,
        flow_id=flow.id,
        org_id=default_org.id,
        definition=definition,
        parent_run_id=parent.id,
    )

    # ...and existing children don't consume slots either. Retire the parent so
    # only the child remains in flight.
    await _add_run(
        db_session, flow, default_org.id, status=RunStatus.RUNNING, parent_run_id=parent.id
    )
    parent.status = RunStatus.SUCCESS
    await db_session.commit()
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=default_org.id, definition=definition
    )


# ── Rolling window ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rate_limit_counts_only_the_trailing_window(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    definition = _definition(max_runs_per_window=2, window_seconds=600)
    now = datetime.now(UTC)

    # Two runs, but one is older than the window → one slot still free.
    await _add_run(
        db_session,
        flow,
        default_org.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(seconds=1200),
    )
    await _add_run(
        db_session,
        flow,
        default_org.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(seconds=60),
    )
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=default_org.id, definition=definition, now=now
    )

    await _add_run(
        db_session,
        flow,
        default_org.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(seconds=30),
    )
    with pytest.raises(HTTPException) as exc:
        await enforce_run_limits(
            db_session, flow_id=flow.id, org_id=default_org.id, definition=definition, now=now
        )
    assert exc.value.status_code == 429
    assert "per 600s" in str(exc.value.detail)
    # The run of 60 s ago leaves the 600 s window in 540 s.
    assert exc.value.headers == {"Retry-After": "541"}
    await enforce_run_limits(
        db_session,
        flow_id=flow.id,
        org_id=default_org.id,
        definition=definition,
        now=now + timedelta(seconds=541),
    )

    # With the limit since lowered to 1, both runs have to leave: 570 s.
    with pytest.raises(HTTPException) as exc:
        await enforce_run_limits(
            db_session,
            flow_id=flow.id,
            org_id=default_org.id,
            definition=_definition(max_runs_per_window=1, window_seconds=600),
            now=now,
        )
    assert exc.value.headers == {"Retry-After": "571"}


# ── Cooldown ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cooldown_blocks_until_it_elapses(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    definition = _definition(cooldown_seconds=120)
    now = datetime.now(UTC)
    await _add_run(
        db_session,
        flow,
        default_org.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(seconds=30),
    )

    with pytest.raises(HTTPException) as exc:
        await enforce_run_limits(
            db_session, flow_id=flow.id, org_id=default_org.id, definition=definition, now=now
        )
    assert exc.value.status_code == 429
    assert "cooldown" in str(exc.value.detail)
    assert exc.value.headers == {"Retry-After": "91"}

    # Once the cooldown has passed the same flow is admitted again.
    await enforce_run_limits(
        db_session,
        flow_id=flow.id,
        org_id=default_org.id,
        definition=definition,
        now=now + timedelta(seconds=120),
    )


@pytest.mark.asyncio
async def test_first_ever_run_is_never_blocked_by_cooldown(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    await enforce_run_limits(
        db_session,
        flow_id=flow.id,
        org_id=default_org.id,
        definition=_definition(cooldown_seconds=3600),
    )


# ── Scope ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_limits_are_scoped_per_organization(
    db_session: AsyncSession, default_org, second_org
):
    """A shared flow gives each tenant its own budget."""
    flow = await _make_flow(db_session, default_org.id)
    await _add_run(db_session, flow, default_org.id, status=RunStatus.RUNNING)

    definition = _definition(max_concurrent_runs=1)
    with pytest.raises(HTTPException):
        await enforce_run_limits(
            db_session, flow_id=flow.id, org_id=default_org.id, definition=definition
        )
    # The other org's budget is untouched by the first org's run.
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=second_org.id, definition=definition
    )


@pytest.mark.asyncio
async def test_flow_without_limits_admits_everything(db_session: AsyncSession, default_org):
    flow = await _make_flow(db_session, default_org.id)
    for _ in range(5):
        await _add_run(db_session, flow, default_org.id, status=RunStatus.RUNNING)
    await enforce_run_limits(
        db_session, flow_id=flow.id, org_id=default_org.id, definition=flow.definition_json
    )
