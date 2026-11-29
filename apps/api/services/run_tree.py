# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read the runs nested below a run: summaries for the run list, and the tree.

A run's ``flow.run`` step starts a child run, which may start children of its
own. ``runs.parent_run_id`` links each child to its parent and is indexed
(migration 021), so the runs below a run are found by one recursive CTE that
walks that link downwards. Two readers share it:

- :func:`load_descendant_summaries` counts, for a whole page of the run list
  in one query, every run below each listed run, and names the first that
  failed and the first waiting for an approval.
- :func:`load_run_tree` returns every run below one run, depth first, for the
  expandable group on the Runs page.

Both read only what the caller's organization may read (the same
``org_read_filter`` as the list and the detail view), skip a deleted run
together with everything below it (as ``RunDetail.child_runs`` does), and stop
:data:`MAX_TREE_DEPTH` levels down. Nesting is refused past 16 levels when a
child run is created (``_ensure_nested_run_allowed`` in
:mod:`apps.api.services.runs`), so the bound only keeps a corrupt parent link
from recursing without end.
"""

from collections import defaultdict
from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import CTE, Integer, case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.core.enums import RunStatus, StepStatus

from ..models import Run as RunModel, StepRun as StepRunModel
from ..schemas import RunDescendantRef, RunDescendantSummary, RunTree, RunTreeNode
from ..tenancy import OrgContext
from ..tenancy_orm import org_read_filter

#: Levels the recursive walk descends before it stops. Twice the nesting limit
#: enforced at creation, so no tree that could legitimately exist is cut.
MAX_TREE_DEPTH = 32
#: Runs one tree request returns unless it asks for fewer or more.
DEFAULT_TREE_MAX_NODES = 500
#: The most runs one tree request may ask for.
MAX_TREE_MAX_NODES = 2000

_ONE = literal_column("1", Integer)


def _descendants_cte(root_ids: Collection[UUID], org: OrgContext, *, name: str) -> CTE:
    """Every readable, non-deleted run below ``root_ids``, with the root it descends from.

    The recursive step joins children on ``parent_run_id``, which the
    ``ix_runs_parent_run_id`` index serves, so the walk costs one index probe
    per run it finds rather than a scan of the organization's runs.
    """
    anchor = select(
        RunModel.parent_run_id.label("root_id"),
        RunModel.id.label("run_id"),
        _ONE.label("depth"),
        RunModel.status.label("status"),
        RunModel.created_at.label("created_at"),
        RunModel.finished_at.label("finished_at"),
    ).where(
        RunModel.parent_run_id.in_(list(root_ids)),
        RunModel.deleted_at.is_(None),
        org_read_filter(RunModel, org),
    )
    tree = anchor.cte(name, recursive=True)
    child = aliased(RunModel, name="child_run")
    return tree.union_all(
        select(
            tree.c.root_id,
            child.id,
            tree.c.depth + _ONE,
            child.status,
            child.created_at,
            child.finished_at,
        )
        .select_from(tree)
        .join(child, child.parent_run_id == tree.c.run_id)
        .where(
            tree.c.depth < MAX_TREE_DEPTH,
            child.deleted_at.is_(None),
            org_read_filter(child, org),
        )
    )


def _last_failed_step_name(step_id: Any) -> Any:
    """Name of the run's last failed step run, optionally of one node only.

    Correlated on the ``runs`` row of the enclosing query.
    """
    failed_step = aliased(StepRunModel, name="failed_step")
    criteria = [failed_step.run_id == RunModel.id, failed_step.status == StepStatus.FAILED]
    if step_id is not None:
        criteria.append(failed_step.step_id == step_id)
    return (
        select(failed_step.name)
        .where(*criteria)
        .order_by(failed_step.sequence.desc())
        .limit(1)
        .correlate(RunModel)
        .scalar_subquery()
    )


async def load_descendant_summaries(
    db: AsyncSession,
    root_ids: Collection[UUID],
    org: OrgContext,
) -> dict[UUID, RunDescendantSummary]:
    """Summarize the runs below each of ``root_ids``, in one query for all of them.

    The query keeps one row per root and status: how many descendants have
    that status, and the first of them. For failures, first means the
    earliest to finish, the deepest on a tie, which is where a failure
    started: it fails each parent after it. For approvals it is the deepest,
    then the oldest. Only those two rows are resolved further, to the run's
    flow, the parent step that started it, and the step it failed in.

    Roots with no descendants are left out of the result.
    """
    if not root_ids:
        return {}

    tree = _descendants_cte(root_ids, org, name="run_descendants")
    partition = (tree.c.root_id, tree.c.status)
    per_status = select(
        tree.c.root_id,
        tree.c.run_id,
        tree.c.depth,
        tree.c.status,
        func.count().over(partition_by=partition).label("status_count"),
        func.row_number()
        .over(
            partition_by=partition,
            order_by=(
                tree.c.finished_at.asc().nulls_last(),
                tree.c.depth.desc(),
                tree.c.created_at.asc(),
                tree.c.run_id.asc(),
            ),
        )
        .label("position"),
    ).subquery("per_status")

    parent_step = aliased(StepRunModel, name="parent_step")
    # The run records the id of the node it failed at; a node that ran more
    # than once (a loop) has a step run per visit, and the latest failed one
    # names it. A run that recorded no node falls back to its last failed
    # step. Two subqueries rather than one ordered by "matches the node":
    # SQLite cannot see an outer column from a subquery's ORDER BY.
    failed_step_name = func.coalesce(
        _last_failed_step_name(RunModel.failed_at_step_id),
        _last_failed_step_name(None),
    )
    stmt = (
        select(
            per_status.c.root_id,
            per_status.c.status,
            per_status.c.status_count,
            per_status.c.depth,
            RunModel.id,
            RunModel.name,
            RunModel.flow_name,
            RunModel.flow_definition_version,
            RunModel.failed_at_step_id,
            parent_step.name,
            case((per_status.c.status == RunStatus.FAILED, failed_step_name), else_=None),
        )
        .select_from(per_status)
        .join(RunModel, RunModel.id == per_status.c.run_id)
        .outerjoin(parent_step, parent_step.id == RunModel.parent_step_run_id)
        .where(per_status.c.position == 1)
    )

    counts: dict[UUID, dict[RunStatus, int]] = defaultdict(dict)
    firsts: dict[UUID, dict[RunStatus, RunDescendantRef]] = defaultdict(dict)
    for (
        root_id,
        status,
        status_count,
        depth,
        run_id,
        run_name,
        flow_name,
        flow_definition_version,
        failed_at_step_id,
        parent_step_name,
        failed_step_name_value,
    ) in (await db.execute(stmt)).all():
        run_status = RunStatus(status)
        counts[root_id][run_status] = int(status_count)
        if run_status not in (RunStatus.FAILED, RunStatus.WAITING_APPROVAL):
            continue
        firsts[root_id][run_status] = RunDescendantRef(
            run_id=run_id,
            run_name=run_name,
            flow_name=flow_name,
            flow_definition_version=flow_definition_version,
            status=run_status,
            depth=int(depth),
            parent_step_name=parent_step_name,
            failed_step_id=failed_at_step_id if run_status == RunStatus.FAILED else None,
            failed_step_name=failed_step_name_value,
        )

    return {
        root_id: RunDescendantSummary(
            total=sum(by_status.values()),
            # Lifecycle (enum declaration) order, so the payload is stable.
            status_counts={
                member.value: by_status[member] for member in RunStatus if member in by_status
            },
            first_failure=firsts[root_id].get(RunStatus.FAILED),
            first_waiting_approval=firsts[root_id].get(RunStatus.WAITING_APPROVAL),
        )
        for root_id, by_status in counts.items()
    }


async def load_run_tree(
    db: AsyncSession,
    root_id: UUID,
    org: OrgContext,
    *,
    max_nodes: int = DEFAULT_TREE_MAX_NODES,
) -> RunTree:
    """Every run below ``root_id``, depth first, capped at ``max_nodes``.

    The query returns the shallowest runs first (by depth, then age), so a cut
    keeps whole levels and never a run without its parent. Each run then
    follows its parent, siblings oldest first. ``truncated`` is set when the
    cap cut the list, or when some run has more children than were returned
    (the depth bound, or the cap falling between siblings).

    The caller has already checked that ``root_id`` is readable in ``org``.
    """
    tree = _descendants_cte([root_id], org, name="run_tree")
    parent_step = aliased(StepRunModel, name="parent_step")
    grandchild = aliased(RunModel, name="grandchild")
    child_count = (
        select(func.count())
        .select_from(grandchild)
        .where(
            grandchild.parent_run_id == RunModel.id,
            grandchild.deleted_at.is_(None),
            org_read_filter(grandchild, org),
        )
        .correlate(RunModel)
        .scalar_subquery()
    )
    stmt = (
        select(
            RunModel.id,
            RunModel.name,
            RunModel.parent_run_id,
            RunModel.parent_step_run_id,
            parent_step.name.label("parent_step_name"),
            tree.c.depth,
            RunModel.status,
            RunModel.flow_id,
            RunModel.flow_name,
            RunModel.flow_definition_version,
            RunModel.display_targets_json,
            RunModel.created_at,
            RunModel.started_at,
            RunModel.finished_at,
            child_count.label("child_count"),
        )
        .select_from(tree)
        .join(RunModel, RunModel.id == tree.c.run_id)
        .outerjoin(parent_step, parent_step.id == RunModel.parent_step_run_id)
        .order_by(tree.c.depth, RunModel.created_at, RunModel.id)
        .limit(max_nodes + 1)
    )
    rows = (await db.execute(stmt)).mappings().all()
    truncated = len(rows) > max_nodes
    rows = rows[:max_nodes]

    # Rows arrive ordered by age within each level, so each list of children
    # is already oldest first.
    children: dict[UUID, list[Any]] = defaultdict(list)
    for row in rows:
        children[row["parent_run_id"]].append(row)

    nodes: list[RunTreeNode] = []
    seen: set[UUID] = {root_id}
    stack = list(reversed(children.get(root_id, [])))
    while stack:
        row = stack.pop()
        if row["id"] in seen:
            # Only a cycle in parent links gets here; show each run once.
            continue
        seen.add(row["id"])
        started_at, finished_at = row["started_at"], row["finished_at"]
        nodes.append(
            RunTreeNode(
                id=row["id"],
                name=row["name"],
                parent_run_id=row["parent_run_id"],
                parent_step_run_id=row["parent_step_run_id"],
                parent_step_name=row["parent_step_name"],
                depth=int(row["depth"]),
                status=row["status"],
                flow_id=row["flow_id"],
                flow_name=row["flow_name"],
                flow_definition_version=row["flow_definition_version"],
                display_targets_json=row["display_targets_json"] or {},
                created_at=row["created_at"],
                started_at=started_at,
                finished_at=finished_at,
                duration=(
                    (finished_at - started_at).total_seconds()
                    if started_at is not None and finished_at is not None
                    else None
                ),
                child_count=int(row["child_count"] or 0),
            )
        )
        stack.extend(reversed(children.get(row["id"], [])))

    if any(node.child_count > len(children.get(node.id, ())) for node in nodes):
        truncated = True

    return RunTree(run_id=root_id, nodes=nodes, truncated=truncated, max_nodes=max_nodes)
