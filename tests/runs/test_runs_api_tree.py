# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Child runs on the run list: the top-level filter, descendant summaries, the tree.

The tree under test, created in this order (``*`` marks a deleted run)::

    renew (FAILED)
    ├── issue (SUCCESS)            step "Issue certificate"
    │   └── record (SUCCESS)       step "Record issuance"
    └── deploy (FAILED)            step "Deploy", finished last
        ├── verify (FAILED)        step "Verify served fingerprint", finished first,
        │                          failed in its step "Compare fingerprints"
        └── *rollback (SUCCESS)    deleted, with its own child below it
            └── note (SUCCESS)
    approve-flow (RUNNING)
    └── gate (WAITING_APPROVAL)    step "Ask for sign-off"
    lonely (SUCCESS)               no children
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Organization, Run as RunModel, StepRun as StepRunModel
from apps.api.routers.runs import get_run_filter_options, get_run_tree, list_runs
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus, StepStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

BASE = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)


def _run(
    name: str,
    *,
    status: RunStatus = RunStatus.SUCCESS,
    minute: int = 0,
    parent: RunModel | None = None,
    parent_step: StepRunModel | None = None,
    finished_minute: int | None = None,
    org_id: UUID = DEFAULT_ORG_ID,
    flow_name: str | None = None,
    failed_at_step_id: str | None = None,
    deleted: bool = False,
) -> RunModel:
    created = BASE + timedelta(minutes=minute)
    return RunModel(
        id=uuid4(),
        name=name,
        org_id=org_id,
        flow_id=None,
        flow_version=1,
        flow_name=flow_name or f"flows/{name}",
        flow_definition_version=3,
        workflow_id=f"wf-{uuid4()}",
        status=status,
        related_targets_json={},
        display_targets_json={"primary": [f"{name}-host"]},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=created,
        started_at=created,
        finished_at=(
            BASE + timedelta(minutes=finished_minute) if finished_minute is not None else None
        ),
        created_by="flow" if parent is not None else "alice",
        parent_run_id=parent.id if parent is not None else None,
        parent_step_run_id=parent_step.id if parent_step is not None else None,
        failed_at_step_id=failed_at_step_id,
        deleted_at=BASE if deleted else None,
    )


def _step(run: RunModel, step_id: str, name: str, *, status=StepStatus.SUCCESS, sequence=1):
    return StepRunModel(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        name=name,
        handler="flow.run",
        sequence=sequence,
        status=status,
    )


@dataclass
class Forest:
    """The runs above, by name."""

    runs: dict[str, RunModel]

    def __getitem__(self, name: str) -> RunModel:
        return self.runs[name]


async def _add(db: AsyncSession, *rows) -> None:
    db.add_all(rows)
    await db.commit()


@pytest_asyncio.fixture
async def forest(db_session: AsyncSession) -> Forest:
    renew = _run("renew", status=RunStatus.FAILED, minute=0, finished_minute=30)
    approve_flow = _run("approve-flow", status=RunStatus.RUNNING, minute=40)
    lonely = _run("lonely", minute=50, finished_minute=51)
    await _add(db_session, renew, approve_flow, lonely)

    issue_step = _step(renew, "issue", "Issue certificate", sequence=1)
    deploy_step = _step(renew, "deploy", "Deploy", status=StepStatus.FAILED, sequence=2)
    gate_step = _step(approve_flow, "gate", "Ask for sign-off")
    await _add(db_session, issue_step, deploy_step, gate_step)

    issue = _run("issue", minute=1, finished_minute=5, parent=renew, parent_step=issue_step)
    deploy = _run(
        "deploy",
        status=RunStatus.FAILED,
        minute=6,
        finished_minute=29,
        parent=renew,
        parent_step=deploy_step,
        failed_at_step_id="verify",
    )
    gate = _run(
        "gate",
        status=RunStatus.WAITING_APPROVAL,
        minute=41,
        parent=approve_flow,
        parent_step=gate_step,
    )
    await _add(db_session, issue, deploy, gate)

    record_step = _step(issue, "record", "Record issuance")
    verify_step = _step(
        deploy, "verify", "Verify served fingerprint", status=StepStatus.FAILED, sequence=1
    )
    rollback_step = _step(deploy, "rollback", "Roll back", sequence=2)
    await _add(db_session, record_step, verify_step, rollback_step)

    record = _run("record", minute=2, finished_minute=3, parent=issue, parent_step=record_step)
    verify = _run(
        "verify",
        status=RunStatus.FAILED,
        minute=7,
        finished_minute=20,
        parent=deploy,
        parent_step=verify_step,
        failed_at_step_id="compare",
    )
    rollback = _run(
        "rollback",
        minute=21,
        finished_minute=25,
        parent=deploy,
        parent_step=rollback_step,
        deleted=True,
    )
    await _add(db_session, record, verify, rollback)

    # The step verify failed in, beside one it passed: the failed one is named.
    await _add(
        db_session,
        _step(verify, "fetch", "Fetch the served certificate", sequence=1),
        _step(verify, "compare", "Compare fingerprints", status=StepStatus.FAILED, sequence=2),
    )
    note = _run("note", minute=22, finished_minute=23, parent=rollback)
    await _add(db_session, note)

    return Forest(
        runs={
            run.name: run
            for run in (
                renew,
                approve_flow,
                lonely,
                issue,
                deploy,
                gate,
                record,
                verify,
                rollback,
                note,
            )
        }
    )


async def _list(db: AsyncSession, **kwargs):
    return await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db,
        page=kwargs.pop("page", 1),
        per_page=kwargs.pop("per_page", 50),
        include_deleted=False,
        sort_by="created_at",
        sort_dir="asc",
        **kwargs,
    )


# ---------------------------------------------------------------------------
# The top-level filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_top_level_lists_only_runs_without_a_parent(db_session, forest) -> None:
    flat = await _list(db_session)
    # Every run that is not deleted, children included (rollback is deleted;
    # note, below it, is not, so the flat list still shows it).
    assert [item.name for item in flat.items] == [
        "renew",
        "issue",
        "record",
        "deploy",
        "verify",
        "note",
        "approve-flow",
        "gate",
        "lonely",
    ]

    top = await _list(db_session, top_level=True)
    assert [item.name for item in top.items] == ["renew", "approve-flow", "lonely"]
    assert top.total == 3


@pytest.mark.asyncio
async def test_top_level_pages_and_totals_count_top_level_runs_only(db_session, forest) -> None:
    first = await _list(db_session, top_level=True, per_page=2)
    assert first.total == 3
    assert first.total_pages == 2
    assert [item.name for item in first.items] == ["renew", "approve-flow"]

    second = await _list(db_session, top_level=True, per_page=2, page=2)
    assert [item.name for item in second.items] == ["lonely"]


@pytest.mark.asyncio
async def test_filters_apply_to_the_top_level_runs(db_session, forest) -> None:
    # Three runs failed, but only one of them is top-level.
    failed = await _list(db_session, top_level=True, statuses=["FAILED"])
    assert [item.name for item in failed.items] == ["renew"]

    # A top-level run never has a parent, so the subflow filter finds nothing.
    subflow = await _list(db_session, top_level=True, triggered_by=["subflow"])
    assert subflow.total == 0


@pytest.mark.asyncio
async def test_filter_options_for_top_level_runs(db_session, forest) -> None:
    every = await get_run_filter_options(org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False)
    assert "subflow" in every.triggered_by
    assert "flows/verify" in every.flow_names

    top = await get_run_filter_options(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False, top_level=True
    )
    assert top.triggered_by == ["manual"]
    assert top.flow_names == ["flows/approve-flow", "flows/lonely", "flows/renew"]
    assert top.statuses == [
        RunStatus.RUNNING.value,
        RunStatus.SUCCESS.value,
        RunStatus.FAILED.value,
    ]


# ---------------------------------------------------------------------------
# Descendant summaries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summaries_are_left_out_unless_asked_for(db_session, forest) -> None:
    result = await _list(db_session, top_level=True)
    assert all(item.descendants is None for item in result.items)


@pytest.mark.asyncio
async def test_summary_counts_every_descendant_and_names_the_first_failure(
    db_session, forest
) -> None:
    result = await _list(db_session, top_level=True, include_descendants=True)
    by_name = {item.name: item for item in result.items}

    renew = by_name["renew"].descendants
    assert renew is not None
    # issue, record, deploy and verify: two levels deep. The deleted rollback
    # and the note below it are not counted.
    assert renew.total == 4
    assert renew.status_counts == {"SUCCESS": 2, "FAILED": 2}

    # deploy and verify both failed; verify finished first, two levels down,
    # so the failure started there, in its own "Compare fingerprints" step.
    failure = renew.first_failure
    assert failure is not None
    assert failure.run_id == forest["verify"].id
    assert failure.run_name == "verify"
    assert failure.flow_name == "flows/verify"
    assert failure.flow_definition_version == 3
    assert failure.depth == 2
    assert failure.parent_step_name == "Verify served fingerprint"
    assert failure.failed_step_id == "compare"
    assert failure.failed_step_name == "Compare fingerprints"
    assert renew.first_waiting_approval is None


@pytest.mark.asyncio
async def test_summary_names_a_run_waiting_for_approval(db_session, forest) -> None:
    result = await _list(db_session, top_level=True, include_descendants=True)
    approve = next(item for item in result.items if item.name == "approve-flow").descendants

    assert approve is not None
    assert approve.total == 1
    assert approve.status_counts == {"WAITING_APPROVAL": 1}
    assert approve.first_failure is None
    waiting = approve.first_waiting_approval
    assert waiting is not None
    assert waiting.run_id == forest["gate"].id
    assert waiting.depth == 1
    assert waiting.parent_step_name == "Ask for sign-off"
    assert waiting.failed_step_name is None


@pytest.mark.asyncio
async def test_a_run_without_children_has_an_empty_summary(db_session, forest) -> None:
    result = await _list(db_session, top_level=True, include_descendants=True)
    lonely = next(item for item in result.items if item.name == "lonely").descendants

    assert lonely is not None
    assert lonely.total == 0
    assert lonely.status_counts == {}
    assert lonely.first_failure is None


@pytest.mark.asyncio
async def test_summary_of_a_child_run_counts_below_it(db_session, forest) -> None:
    # In the flat list a child run carries its own summary too.
    result = await _list(db_session, include_descendants=True, statuses=["FAILED"])
    deploy = next(item for item in result.items if item.name == "deploy").descendants
    assert deploy is not None
    assert deploy.total == 1
    assert deploy.first_failure is not None
    assert deploy.first_failure.run_id == forest["verify"].id
    assert deploy.first_failure.depth == 1


# ---------------------------------------------------------------------------
# The tree endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tree_lists_descendants_depth_first(db_session, forest) -> None:
    tree = await get_run_tree(run_id=forest["renew"].id, org=DEFAULT_ORG_CTX, db=db_session)

    assert tree.run_id == forest["renew"].id
    assert tree.truncated is False
    # Each run follows its parent, siblings oldest first; the deleted
    # rollback is left out with the note below it.
    assert [(node.name, node.depth) for node in tree.nodes] == [
        ("issue", 1),
        ("record", 2),
        ("deploy", 1),
        ("verify", 2),
    ]
    by_name = {node.name: node for node in tree.nodes}
    assert by_name["issue"].parent_run_id == forest["renew"].id
    assert by_name["record"].parent_run_id == forest["issue"].id
    assert by_name["verify"].parent_run_id == forest["deploy"].id
    assert by_name["issue"].parent_step_name == "Issue certificate"
    assert by_name["verify"].parent_step_name == "Verify served fingerprint"
    assert by_name["record"].parent_step_run_id is not None
    # The deleted rollback is no child of deploy's any more.
    assert by_name["deploy"].child_count == 1
    assert by_name["verify"].child_count == 0
    assert by_name["issue"].child_count == 1

    verify = by_name["verify"]
    assert verify.status == RunStatus.FAILED
    assert verify.flow_name == "flows/verify"
    assert verify.flow_definition_version == 3
    assert verify.display_targets_json == {"primary": ["verify-host"]}
    assert verify.duration == pytest.approx(13 * 60)
    assert verify.started_at is not None


@pytest.mark.asyncio
async def test_tree_of_a_run_without_children_is_empty(db_session, forest) -> None:
    tree = await get_run_tree(run_id=forest["lonely"].id, org=DEFAULT_ORG_CTX, db=db_session)
    assert tree.nodes == []
    assert tree.truncated is False


@pytest.mark.asyncio
async def test_tree_is_cut_to_its_shallowest_runs(db_session, forest) -> None:
    tree = await get_run_tree(
        run_id=forest["renew"].id, org=DEFAULT_ORG_CTX, db=db_session, max_nodes=2
    )

    assert tree.truncated is True
    assert tree.max_nodes == 2
    # Whole levels first: both children are kept, both grandchildren cut,
    # and each kept run still says it has a child.
    assert [(node.name, node.depth) for node in tree.nodes] == [("issue", 1), ("deploy", 1)]
    assert [node.child_count for node in tree.nodes] == [1, 1]


@pytest.mark.asyncio
async def test_tree_cut_between_siblings_is_truncated(db_session, forest) -> None:
    tree = await get_run_tree(
        run_id=forest["renew"].id, org=DEFAULT_ORG_CTX, db=db_session, max_nodes=3
    )
    assert tree.truncated is True
    assert [node.name for node in tree.nodes] == ["issue", "record", "deploy"]


@pytest.mark.asyncio
async def test_tree_with_exactly_max_nodes_is_complete(db_session, forest) -> None:
    tree = await get_run_tree(
        run_id=forest["renew"].id, org=DEFAULT_ORG_CTX, db=db_session, max_nodes=4
    )
    assert tree.truncated is False
    assert len(tree.nodes) == 4


@pytest.mark.asyncio
async def test_tree_of_a_child_run_starts_below_it(db_session, forest) -> None:
    tree = await get_run_tree(run_id=forest["deploy"].id, org=DEFAULT_ORG_CTX, db=db_session)
    assert [(node.name, node.depth) for node in tree.nodes] == [("verify", 1)]


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def other_org(db_session: AsyncSession) -> Organization:
    org = Organization(id=uuid4(), slug="org-other", name="Other Org", is_active=True)
    db_session.add(org)
    await db_session.commit()
    return org


@pytest.mark.asyncio
async def test_tree_of_another_organizations_run_is_404(db_session, forest, other_org) -> None:
    foreign = _run("foreign", org_id=other_org.id)
    await _add(db_session, foreign)
    await _add(db_session, _run("foreign-child", org_id=other_org.id, parent=foreign, minute=1))

    with pytest.raises(HTTPException) as exc_info:
        await get_run_tree(run_id=foreign.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as exc_info:
        await get_run_tree(run_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_runs_of_another_organization_never_join_a_tree(
    db_session, forest, other_org
) -> None:
    # A child row pointing across organizations cannot be created through the
    # API, but if one existed it must not leak into this org's tree or counts.
    stray = _run("stray", org_id=other_org.id, parent=forest["renew"], minute=8)
    await _add(db_session, stray)

    tree = await get_run_tree(run_id=forest["renew"].id, org=DEFAULT_ORG_CTX, db=db_session)
    assert "stray" not in {node.name for node in tree.nodes}

    result = await _list(db_session, top_level=True, include_descendants=True)
    renew = next(item for item in result.items if item.name == "renew").descendants
    assert renew is not None
    assert renew.total == 4


@pytest.mark.asyncio
async def test_tree_of_a_shared_organization_run_follows_the_read_fallback(
    db_session, forest
) -> None:
    shared = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(shared)
    await db_session.commit()
    shared_root = _run("shared-root", org_id=shared.id, minute=60)
    await _add(db_session, shared_root)
    await _add(db_session, _run("shared-child", org_id=shared.id, parent=shared_root, minute=61))

    # Readable where GET /runs/{run_id} is: through the shared-org fallback...
    with org_context_vars(DEFAULT_ORG_ID, shared.id):
        tree = await get_run_tree(run_id=shared_root.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert [node.name for node in tree.nodes] == ["shared-child"]

    # ...and not without it.
    with pytest.raises(HTTPException) as exc_info:
        await get_run_tree(run_id=shared_root.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert exc_info.value.status_code == 404
