# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the recursive child-run queries behind the grouped Runs view.

``apps/api/services/run_tree.py`` walks ``runs.parent_run_id`` with a
recursive CTE. The rest of the suite runs it on SQLite
(``tests/runs/test_runs_api_tree.py``), which is lax about the things
PostgreSQL checks: that both halves of the recursive union agree on each
column's type (the ``run_status`` enum, the literal depth), and how the window
functions and correlated subqueries are planned. Like
``tests/db/test_run_events_postgresql.py``, this runs only against the
migrated PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skips
otherwise.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import Organization, Run, StepRun
from apps.api.services.run_tree import load_descendant_summaries, load_run_tree
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus, StepStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

BASE = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    """A session on the migrated database; deletes the runs it made afterwards."""
    engine = create_async_engine(_PG_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    created_runs: list[UUID] = []
    try:
        async with factory() as session:
            assert await session.get(Organization, DEFAULT_ORG_ID) is not None, (
                "HEGEMONY_TEST_DATABASE_URL must name a migrated database"
            )
            session.info["created_runs"] = created_runs
            yield session
    finally:
        async with factory() as session:
            await session.execute(delete(StepRun).where(StepRun.run_id.in_(created_runs)))
            await session.execute(delete(Run).where(Run.id.in_(created_runs)))
            await session.commit()
        await engine.dispose()


async def _run(
    db: AsyncSession,
    name: str,
    *,
    minute: int,
    status: RunStatus = RunStatus.SUCCESS,
    parent: Run | None = None,
    parent_step: StepRun | None = None,
    finished_minute: int | None = None,
    failed_at_step_id: str | None = None,
) -> Run:
    run = Run(
        id=uuid4(),
        name=f"{name}-{uuid4().hex[:8]}",
        org_id=DEFAULT_ORG_ID,
        flow_name=f"flows/{name}",
        flow_version=1,
        flow_definition_version=2,
        workflow_id=f"wf-{uuid4()}",
        status=status,
        display_targets_json={"primary": [name]},
        created_at=BASE + timedelta(minutes=minute),
        started_at=BASE + timedelta(minutes=minute),
        finished_at=BASE + timedelta(minutes=finished_minute) if finished_minute else None,
        parent_run_id=parent.id if parent else None,
        parent_step_run_id=parent_step.id if parent_step else None,
        failed_at_step_id=failed_at_step_id,
    )
    db.add(run)
    await db.commit()
    db.info["created_runs"].append(run.id)
    return run


async def _step(
    db: AsyncSession, run: Run, step_id: str, name: str, status=StepStatus.SUCCESS
) -> StepRun:
    step = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        name=name,
        handler="flow.run",
        sequence=1,
        status=status,
    )
    db.add(step)
    await db.commit()
    return step


@pytest.mark.asyncio
async def test_summary_and_tree_on_postgresql(db: AsyncSession) -> None:
    root = await _run(db, "renew", minute=0, status=RunStatus.FAILED, finished_minute=30)
    other_root = await _run(db, "approve", minute=1, status=RunStatus.RUNNING)
    deploy_step = await _step(db, root, "deploy", "Deploy", StepStatus.FAILED)
    gate_step = await _step(db, other_root, "gate", "Ask for sign-off")
    deploy = await _run(
        db,
        "deploy",
        minute=2,
        status=RunStatus.FAILED,
        parent=root,
        parent_step=deploy_step,
        finished_minute=29,
        failed_at_step_id="verify",
    )
    await _run(db, "issue", minute=3, parent=root, finished_minute=4)
    await _run(
        db,
        "gate",
        minute=4,
        status=RunStatus.WAITING_APPROVAL,
        parent=other_root,
        parent_step=gate_step,
    )
    verify_step = await _step(db, deploy, "verify", "Verify served fingerprint", StepStatus.FAILED)
    verify = await _run(
        db,
        "verify",
        minute=5,
        status=RunStatus.FAILED,
        parent=deploy,
        parent_step=verify_step,
        finished_minute=20,
        failed_at_step_id="compare",
    )
    await _step(db, verify, "compare", "Compare fingerprints", StepStatus.FAILED)

    summaries = await load_descendant_summaries(db, [root.id, other_root.id], DEFAULT_ORG_CTX)

    renew = summaries[root.id]
    assert renew.total == 3
    assert renew.status_counts == {"SUCCESS": 1, "FAILED": 2}
    assert renew.first_failure is not None
    assert renew.first_failure.run_id == verify.id
    assert renew.first_failure.depth == 2
    assert renew.first_failure.parent_step_name == "Verify served fingerprint"
    assert renew.first_failure.failed_step_name == "Compare fingerprints"

    approve = summaries[other_root.id]
    assert approve.status_counts == {"WAITING_APPROVAL": 1}
    assert approve.first_waiting_approval is not None
    assert approve.first_waiting_approval.parent_step_name == "Ask for sign-off"

    tree = await load_run_tree(db, root.id, DEFAULT_ORG_CTX)
    assert [(node.flow_name, node.depth) for node in tree.nodes] == [
        ("flows/deploy", 1),
        ("flows/verify", 2),
        ("flows/issue", 1),
    ]
    assert tree.nodes[0].child_count == 1
    assert tree.nodes[0].parent_step_name == "Deploy"
    assert tree.truncated is False

    cut = await load_run_tree(db, root.id, DEFAULT_ORG_CTX, max_nodes=2)
    assert [node.flow_name for node in cut.nodes] == ["flows/deploy", "flows/issue"]
    assert cut.truncated is True
