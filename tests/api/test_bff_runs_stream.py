# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The run-event SSE stream must fully drain a finished run's backlog.

Regression tests for the replay-truncation defect: the generator used to
check terminal status after every page, so a finished run with more events
than one PAGE_LIMIT fetch replayed only its first page before ``complete``.
"""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

import apps.api.routers.bff_runs as bff_runs
from apps.api.auth.principal import Principal
from apps.api.models import OrgMembership, Run, RunEvent, User
from packages.core.enums import EventKind, RunStatus


def _viewer_principal(sub: str) -> Principal:
    return Principal(
        sub=sub,
        username="viewer",
        email=None,
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.fixture
def _patch_session(db_session, monkeypatch):
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(bff_runs, "async_session_factory", fake_factory)
    return fake_factory


async def _terminal_run_with_events(db_session, org_id, event_count: int) -> Run:
    run = Run(
        id=uuid4(),
        name="drain-run",
        flow_name="drain-run",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.SUCCESS,
        org_id=org_id,
    )
    db_session.add(run)
    await db_session.flush()
    db_session.add_all(
        RunEvent(
            id=uuid4(),
            run_id=run.id,
            seq=i,
            kind=EventKind.PROGRESS,
            message=f"line {i}",
            attrs={"milestone": "output", "stream": "stdout"},
        )
        for i in range(1, event_count + 1)
    )
    await db_session.commit()
    return run


async def _viewer_in(db_session, org_id, sub: str) -> None:
    user = User(sub=sub, username=sub, is_active=True)
    db_session.add(user)
    await db_session.flush()
    db_session.add(OrgMembership(user_id=user.id, org_id=org_id, role="viewer"))
    await db_session.commit()


async def _collect_frames(response) -> list[tuple[str, str]]:
    """Drain the SSE body into (event, data-line) tuples."""
    frames: list[tuple[str, str]] = []
    async for chunk in response.body_iterator:
        for block in chunk.split("\n\n"):
            if not block.strip():
                continue
            lines = block.split("\n")
            event = lines[0].removeprefix("event: ")
            data = lines[1].removeprefix("data: ") if len(lines) > 1 else ""
            frames.append((event, data))
    return frames


class TestFinishedRunReplayDrain:
    @pytest.mark.asyncio
    async def test_replay_drains_past_one_page(self, db_session, default_org, _patch_session):
        """A finished run larger than one page replays every event."""
        event_count = bff_runs.PAGE_LIMIT * 2 + 50
        run = await _terminal_run_with_events(db_session, default_org.id, event_count)
        await _viewer_in(db_session, default_org.id, "kc-drain-1")

        resp = await bff_runs.stream_run_events(
            run_id=run.id, principal=_viewer_principal("kc-drain-1")
        )
        frames = await _collect_frames(resp)

        run_events = [f for f in frames if f[0] == "run_event"]
        assert len(run_events) == event_count
        assert frames[0][0] == "connected"
        assert frames[-1][0] == "complete"
        assert f'"last_seq": {event_count}' in frames[-1][1]

    @pytest.mark.asyncio
    async def test_exact_page_multiple_still_completes(
        self, db_session, default_org, _patch_session
    ):
        """An exact PAGE_LIMIT multiple drains via one empty final fetch."""
        event_count = bff_runs.PAGE_LIMIT
        run = await _terminal_run_with_events(db_session, default_org.id, event_count)
        await _viewer_in(db_session, default_org.id, "kc-drain-2")

        resp = await bff_runs.stream_run_events(
            run_id=run.id, principal=_viewer_principal("kc-drain-2")
        )
        frames = await _collect_frames(resp)

        assert len([f for f in frames if f[0] == "run_event"]) == event_count
        assert frames[-1][0] == "complete"

    @pytest.mark.asyncio
    async def test_short_run_completes_immediately(self, db_session, default_org, _patch_session):
        """A finished run under one page still completes on the first pass."""
        run = await _terminal_run_with_events(db_session, default_org.id, 3)
        await _viewer_in(db_session, default_org.id, "kc-drain-3")

        resp = await bff_runs.stream_run_events(
            run_id=run.id, principal=_viewer_principal("kc-drain-3")
        )
        frames = await _collect_frames(resp)

        assert len([f for f in frames if f[0] == "run_event"]) == 3
        assert frames[-1][0] == "complete"

    @pytest.mark.asyncio
    async def test_after_seq_resume_drains_remainder(self, db_session, default_org, _patch_session):
        """Resuming mid-backlog replays only events past the cursor."""
        event_count = bff_runs.PAGE_LIMIT + 30
        run = await _terminal_run_with_events(db_session, default_org.id, event_count)
        await _viewer_in(db_session, default_org.id, "kc-drain-4")

        resume_at = bff_runs.PAGE_LIMIT + 10
        resp = await bff_runs.stream_run_events(
            run_id=run.id,
            principal=_viewer_principal("kc-drain-4"),
            after_seq=resume_at,
        )
        frames = await _collect_frames(resp)

        assert len([f for f in frames if f[0] == "run_event"]) == event_count - resume_at
        assert frames[-1][0] == "complete"
