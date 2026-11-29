# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run detail must report every fork and join node's state.

Fork and join nodes have no step run: their state lives only in run events.
Run detail returns just the newest 50 events, so on a long run the early
forks and joins fell out of that window and the run graph drew them as never
reached. ``fork_states``/``join_states`` are rebuilt from all of the run's
fork/join events instead.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run as RunModel, RunEvent as RunEventModel
from apps.api.routers.runs import get_run
from apps.api.services.run_events import load_run_graph_states
from packages.core.enums import EventKind, RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

Event = tuple[EventKind, str | None, dict[str, Any]]


def _fork(node_id: str, branches: int) -> Event:
    return (
        EventKind.GRAPH_FORK_SPLIT,
        node_id,
        {"fork_node_id": node_id, "branch_count": branches},
    )


def _arrival(node_id: str, arrived: int, expected: int) -> Event:
    return (
        EventKind.GRAPH_JOIN_ARRIVAL,
        node_id,
        {"join_node_id": node_id, "arrived": arrived, "expected": expected},
    )


def _complete(node_id: str, result: str, completed: int, failed: int = 0) -> Event:
    return (
        EventKind.GRAPH_JOIN_COMPLETE,
        node_id,
        {"join_node_id": node_id, "result": result, "completed": completed, "failed": failed},
    )


def _output(line: int) -> Event:
    return (EventKind.LOG, "build", {"milestone": "output", "line": line})


async def _run_with_events(db_session: AsyncSession, events: list[Event]) -> RunModel:
    run = RunModel(
        id=uuid4(),
        name="graph-state-run",
        flow_id=None,
        flow_version=1,
        flow_name="Graph State Flow",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        org_id=DEFAULT_ORG_CTX.org_id,
    )
    db_session.add(run)
    await db_session.flush()
    db_session.add_all(
        RunEventModel(
            id=uuid4(),
            run_id=run.id,
            seq=seq,
            ts=datetime.now(UTC),
            kind=kind,
            step_id=step_id,
            message=f"event {seq}",
            attrs=attrs,
        )
        for seq, (kind, step_id, attrs) in enumerate(events, start=1)
    )
    await db_session.commit()
    return run


@pytest.mark.asyncio
async def test_early_fork_and_join_survive_the_event_window(db_session: AsyncSession) -> None:
    """The reported bug: 60 output lines push the fork/join events out of the window."""
    run = await _run_with_events(
        db_session,
        [
            _fork("fork_build", 3),
            _arrival("join_build", 1, 3),
            _arrival("join_build", 2, 3),
            _arrival("join_build", 3, 3),
            _complete("join_build", "joined", completed=3),
            *(_output(line) for line in range(60)),
        ],
    )

    detail = await get_run(run_id=run.id, org=DEFAULT_ORG_CTX, db=db_session)

    assert detail.events_truncated is True
    assert all(not event.kind.value.startswith("graph.") for event in detail.events)
    assert [(f.node_id, f.branch_count) for f in detail.fork_states] == [("fork_build", 3)]
    [join] = detail.join_states
    assert (join.node_id, join.arrived, join.expected) == ("join_build", 3, 3)
    assert join.complete is True
    assert join.result == "joined"


@pytest.mark.asyncio
async def test_join_still_waiting_reports_its_arrivals(db_session: AsyncSession) -> None:
    run = await _run_with_events(db_session, [_fork("fork", 2), _arrival("join", 1, 2), _output(1)])

    _, joins = await load_run_graph_states(db_session, run.id)

    [join] = joins
    assert (join.arrived, join.expected, join.complete, join.result) == (1, 2, False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["join_failed", "cancelled"])
async def test_join_that_did_not_join_reports_its_outcome(
    db_session: AsyncSession, result: str
) -> None:
    """'cancelled' is what an any-mode join fires when all its branches were cancelled."""
    run = await _run_with_events(
        db_session,
        [_arrival("join", 1, 2), _arrival("join", 2, 2), _complete("join", result, 0, 1)],
    )

    _, joins = await load_run_graph_states(db_session, run.id)

    [join] = joins
    assert (join.arrived, join.expected, join.complete, join.result) == (2, 2, True, result)


@pytest.mark.asyncio
async def test_join_in_a_loop_reports_its_latest_iteration(db_session: AsyncSession) -> None:
    """The next iteration's first arrival re-arms a join that already fired."""
    run = await _run_with_events(
        db_session,
        [
            _arrival("join", 1, 2),
            _arrival("join", 2, 2),
            _complete("join", "joined", 2),
            _arrival("join", 1, 2),
        ],
    )

    _, joins = await load_run_graph_states(db_session, run.id)

    [join] = joins
    assert (join.arrived, join.complete, join.result) == (1, False, None)


@pytest.mark.asyncio
async def test_complete_without_arrival_counts_the_branches(db_session: AsyncSession) -> None:
    run = await _run_with_events(db_session, [_complete("join", "joined", completed=2, failed=1)])

    _, joins = await load_run_graph_states(db_session, run.id)

    [join] = joins
    assert (join.arrived, join.expected, join.complete) == (3, 0, True)


@pytest.mark.asyncio
async def test_falls_back_to_step_id_and_skips_events_naming_no_node(
    db_session: AsyncSession,
) -> None:
    run = await _run_with_events(
        db_session,
        [
            (EventKind.GRAPH_FORK_SPLIT, "fork", {"branch_count": 2}),
            # A malformed node id must not fail the whole run detail.
            (EventKind.GRAPH_FORK_SPLIT, "fork_b", {"fork_node_id": 7, "branch_count": "x"}),
            (EventKind.GRAPH_JOIN_ARRIVAL, None, {"arrived": 1, "expected": 2}),
            (EventKind.GRAPH_JOIN_COMPLETE, None, {"result": "joined"}),
        ],
    )

    forks, joins = await load_run_graph_states(db_session, run.id)

    assert [(f.node_id, f.branch_count) for f in forks] == [("fork", 2), ("fork_b", 0)]
    assert joins == []


@pytest.mark.asyncio
async def test_other_runs_events_do_not_leak_in(db_session: AsyncSession) -> None:
    other = await _run_with_events(db_session, [_fork("other_fork", 2)])
    run = await _run_with_events(db_session, [_output(1)])

    forks, joins = await load_run_graph_states(db_session, run.id)

    assert (forks, joins) == ([], [])
    assert [f.node_id for f in (await load_run_graph_states(db_session, other.id))[0]] == [
        "other_fork"
    ]
