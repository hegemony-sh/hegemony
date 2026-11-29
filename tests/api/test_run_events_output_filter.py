# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The run-events feed must be splittable along the output/milestone axis.

Container and SSH output dominates the event count of a noisy run, so a
caller rendering milestones should not have to download the output stream
only to discard it — and the Logs view should not have to download
milestones it never shows. Both halves must stay lossless: every event
belongs to exactly one side, including events carrying no milestone at all.
"""

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run as RunModel, RunEvent as RunEventModel
from apps.api.routers.runs import list_run_events
from packages.core.enums import EventKind, RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# seq -> attrs. Covers the three shapes a real run produces: output lines,
# milestone events, and events with no milestone key whatsoever.
_EVENT_ATTRS: list[dict[str, object]] = [
    {"milestone": "step_start"},
    {"milestone": "output", "stream": "stdout"},
    {"milestone": "output", "stream": "stderr"},
    {},
    {"milestone": "pull_complete", "image": "python:3.12"},
]


async def _run_with_mixed_events(db_session: AsyncSession) -> RunModel:
    run = RunModel(
        id=uuid4(),
        name="output-filter-run",
        flow_id=None,
        flow_version=1,
        flow_name="Output Filter Flow",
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
            kind=EventKind.PROGRESS,
            message=f"event {seq}",
            attrs=attrs,
        )
        for seq, attrs in enumerate(_EVENT_ATTRS, start=1)
    )
    await db_session.commit()
    return run


async def _seqs(
    db_session: AsyncSession, run: RunModel, output: Literal["include", "exclude", "only"]
) -> list[int]:
    response = await list_run_events(
        run_id=run.id,
        org=DEFAULT_ORG_CTX,
        after_seq=None,
        before_seq=None,
        limit=50,
        output=output,
        db=db_session,
    )
    return [event.seq for event in response.events]


@pytest.mark.asyncio
async def test_include_is_the_unfiltered_feed(db_session: AsyncSession) -> None:
    run = await _run_with_mixed_events(db_session)

    assert await _seqs(db_session, run, "include") == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_only_returns_the_output_stream(db_session: AsyncSession) -> None:
    run = await _run_with_mixed_events(db_session)

    assert await _seqs(db_session, run, "only") == [2, 3]


@pytest.mark.asyncio
async def test_exclude_keeps_events_carrying_no_milestone(db_session: AsyncSession) -> None:
    """Seq 4 has no milestone key: `attrs->>'milestone'` is NULL there.

    A plain `!= 'output'` comparison evaluates to NULL for that row and drops
    it, which would make the two halves lossy against each other.
    """
    run = await _run_with_mixed_events(db_session)

    assert await _seqs(db_session, run, "exclude") == [1, 4, 5]


@pytest.mark.asyncio
async def test_the_two_halves_partition_the_feed(db_session: AsyncSession) -> None:
    run = await _run_with_mixed_events(db_session)

    everything = await _seqs(db_session, run, "include")
    milestones = await _seqs(db_session, run, "exclude")
    output = await _seqs(db_session, run, "only")

    assert sorted(milestones + output) == everything
    assert not set(milestones) & set(output)


@pytest.mark.asyncio
async def test_filtering_composes_with_the_seq_cursor(db_session: AsyncSession) -> None:
    """Paging must apply after filtering, not before.

    A cursor that counted filtered-out rows towards its page would strand
    the caller mid-history.
    """
    run = await _run_with_mixed_events(db_session)

    response = await list_run_events(
        run_id=run.id,
        org=DEFAULT_ORG_CTX,
        after_seq=1,
        before_seq=None,
        limit=1,
        output="exclude",
        db=db_session,
    )

    assert [event.seq for event in response.events] == [4]
    assert response.has_more is True
    assert response.next_seq == 4


@pytest.mark.asyncio
async def test_backward_paging_filters_the_output_half(db_session: AsyncSession) -> None:
    """The Logs tab is the only caller combining before_seq with output=only.

    That path also reverses the page back into chronological order, so the
    filter and the reversal are worth pinning together.
    """
    run = await _run_with_mixed_events(db_session)

    response = await list_run_events(
        run_id=run.id,
        org=DEFAULT_ORG_CTX,
        after_seq=None,
        before_seq=4,
        limit=50,
        output="only",
        db=db_session,
    )

    assert [event.seq for event in response.events] == [2, 3]
    assert response.has_more is False
