# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Helpers for appending and reading sequenced run events."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import EventKind, RunStatus, RunTriggerSource

from ..models import RUN_GRAPH_EVENTS_WHERE, Run, RunEvent, StepRun
from ..schemas import RunForkState, RunJoinState

# ``attrs.milestone`` of the first and the last line of a run's event log.
RUN_STARTED_MILESTONE = "run_started"
RUN_FINISHED_MILESTONE = "run_finished"

_FINISHED_VERBS = {
    RunStatus.SUCCESS: "succeeded",
    RunStatus.FAILED: "failed",
    RunStatus.CANCELLED: "cancelled",
}
# The names the flow editor gives a new terminal. A terminal still named so
# says nothing the status does not, so the finished line leaves it out.
_DEFAULT_TERMINAL_NAMES = {
    RunStatus.SUCCESS: "success",
    RunStatus.FAILED: "failure",
    RunStatus.CANCELLED: "cancelled",
}


async def append_run_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    kind: EventKind,
    message: str,
    step_run_id: UUID | None = None,
    step_id: str | None = None,
    phase: str | None = None,
    attrs: dict | None = None,
    target_role: str | None = None,
    device_id: UUID | None = None,
    ts: datetime | None = None,
) -> RunEvent:
    """Append a run event with the next per-run sequence number."""
    run_lock = await db.execute(select(Run.id).where(Run.id == run_id).with_for_update())
    if run_lock.scalar_one_or_none() is None:
        raise ValueError(f"Run not found: {run_id}")

    max_seq_result = await db.execute(
        select(func.coalesce(func.max(RunEvent.seq), 0)).where(RunEvent.run_id == run_id)
    )
    next_seq = int(max_seq_result.scalar_one()) + 1

    run_event = RunEvent(
        id=uuid4(),
        run_id=run_id,
        step_run_id=step_run_id,
        ts=ts or datetime.now(UTC),
        seq=next_seq,
        kind=kind,
        step_id=step_id,
        phase=phase,
        message=message,
        attrs=attrs or {},
        target_role=target_role,
        device_id=device_id,
    )
    db.add(run_event)
    await db.flush()
    return run_event


@dataclass(frozen=True)
class RunTriggerOrigin:
    """The schedule or webhook endpoint a run was started from."""

    id: UUID
    name: str


async def append_run_started_event(
    db: AsyncSession,
    run: Run,
    *,
    trigger_source: RunTriggerSource,
    actor: str | None = None,
    origin: RunTriggerOrigin | None = None,
    manual_run_override: bool = False,
) -> RunEvent:
    """Open the run's event log with how it was started and by whom or what.

    ``actor`` is the person, for a run started by hand or with a schedule's
    Run now. ``origin`` is the schedule or webhook endpoint. A nested run's
    parent run and step are read from the run itself.
    """
    attrs: dict[str, Any] = {
        "milestone": RUN_STARTED_MILESTONE,
        "trigger_source": trigger_source.value,
        "flow_name": run.flow_name,
        "flow_version": run.flow_definition_version,
    }
    who = actor or "unknown"
    if trigger_source == RunTriggerSource.FLOW:
        message = await _parent_flow_start_message(db, run, attrs)
    elif trigger_source == RunTriggerSource.WEBHOOK:
        if origin:
            attrs |= {"webhook_endpoint_id": str(origin.id), "webhook_endpoint_name": origin.name}
        message = f"Run started by webhook '{origin.name}'" if origin else "Run started by webhook"
    elif trigger_source == RunTriggerSource.SCHEDULE:
        if origin:
            attrs |= {"schedule_id": str(origin.id), "schedule_name": origin.name}
        message = (
            f"Run started by schedule '{origin.name}'" if origin else "Run started by schedule"
        )
    elif trigger_source == RunTriggerSource.RUN_NOW:
        attrs["actor"] = who
        if origin:
            attrs |= {"schedule_id": str(origin.id), "schedule_name": origin.name}
        message = f"Run started by {who} with Run now" + (
            f" on schedule '{origin.name}'" if origin else ""
        )
    else:
        attrs["actor"] = who
        message = f"Run started manually by {who}"
        if manual_run_override:
            attrs["manual_run_override"] = True
            message += ", overriding the flow's block on manual runs"
    return await append_run_event(
        db, run.id, kind=EventKind.STAGE_CHANGE, message=message, attrs=attrs
    )


async def _parent_flow_start_message(db: AsyncSession, run: Run, attrs: dict[str, Any]) -> str:
    parent = None
    if run.parent_run_id is not None:
        parent = (
            await db.execute(select(Run.name, Run.flow_name).where(Run.id == run.parent_run_id))
        ).one_or_none()
    if parent is None:
        return "Run started by parent flow"
    step_name = None
    if run.parent_step_run_id is not None:
        step_name = await db.scalar(
            select(StepRun.name).where(StepRun.id == run.parent_step_run_id)
        )
    attrs |= {
        "parent_run_id": str(run.parent_run_id),
        "parent_run_name": parent.name,
        "parent_flow_name": parent.flow_name,
    }
    detail = f"run '{parent.name}'"
    if step_name:
        attrs |= {"parent_step_run_id": str(run.parent_step_run_id), "parent_step_name": step_name}
        detail += f", step '{step_name}'"
    return f"Run started by parent flow '{parent.flow_name}' ({detail})"


def run_finished_message(
    status: RunStatus,
    *,
    terminal_name: str | None = None,
    actor: str | None = None,
    error: str | None = None,
) -> str:
    """The last line of a run's event log, e.g. ``Run failed at terminal 'Rolled back'``.

    The terminal is named only when it is not the default one for its status
    (*Success*, *Failure*), which would just repeat the status.
    """
    message = f"Run {_FINISHED_VERBS[status]}"
    name = (terminal_name or "").strip()
    if name and name.casefold() != _DEFAULT_TERMINAL_NAMES[status]:
        message += f" at terminal '{name}'"
    if actor:
        message += f" by {actor}"
    if error:
        message += f": {error}"
    return message


async def append_run_finished_event(
    db: AsyncSession,
    run: Run,
    *,
    terminal_id: str | None = None,
    terminal_name: str | None = None,
    actor: str | None = None,
    error: str | None = None,
) -> RunEvent | None:
    """Close the run's event log with its final status.

    Call it in the transaction that moves ``run`` to a terminal status, and
    only when the run was not terminal before, so each run gets one.
    ``terminal_id``/``terminal_name`` are the terminal node the run reached,
    when it reached one; ``actor`` is who cancelled it.

    Returns None, writing nothing, when the run already has its finished line.
    """
    # Two paths can end the same run at once: the worker reporting the end
    # while the run page reconciles with Temporal, or a person cancelling
    # just then. Each saw the run still going, so look again under the run's
    # row lock. The second waits on it until the first commits, then sees
    # the line the first wrote.
    await db.execute(select(Run.id).where(Run.id == run.id).with_for_update())
    already = await db.scalar(
        select(RunEvent.id)
        .where(
            RunEvent.run_id == run.id,
            RunEvent.kind == EventKind.STAGE_CHANGE,
            RunEvent.attrs["milestone"].as_string() == RUN_FINISHED_MILESTONE,
        )
        .limit(1)
    )
    if already is not None:
        return None

    attrs: dict[str, Any] = {"milestone": RUN_FINISHED_MILESTONE, "status": run.status.value}
    if terminal_id:
        attrs["terminal_node_id"] = terminal_id
    if terminal_name:
        attrs["terminal_node_name"] = terminal_name
    if actor:
        attrs["actor"] = actor
    if error:
        attrs["error"] = error
    return await append_run_event(
        db,
        run.id,
        kind=EventKind.STAGE_CHANGE,
        message=run_finished_message(
            run.status, terminal_name=terminal_name, actor=actor, error=error
        ),
        attrs=attrs,
    )


def _count(value: object) -> int:
    return value if isinstance(value, int) else 0


def _node_id(value: object, step_id: str | None) -> str | None:
    return value if isinstance(value, str) and value else step_id


async def load_run_graph_states(
    db: AsyncSession, run_id: UUID
) -> tuple[list[RunForkState], list[RunJoinState]]:
    """Fork and join node state, replayed from all of the run's fork/join events.

    Fork and join nodes have no step run, so their state lives only in these
    events. Run detail sends just the newest events, which on a long run no
    longer hold the early forks and joins. Each node keeps its latest state:
    a join inside a loop body re-arms on the next iteration's first arrival.
    """
    rows = await db.execute(
        select(RunEvent.kind, RunEvent.step_id, RunEvent.attrs)
        .where(RunEvent.run_id == run_id, text(RUN_GRAPH_EVENTS_WHERE))
        .order_by(RunEvent.seq)
    )
    forks: dict[str, RunForkState] = {}
    joins: dict[str, RunJoinState] = {}
    for kind, step_id, attrs in rows:
        if kind == EventKind.GRAPH_FORK_SPLIT:
            node_id = _node_id(attrs.get("fork_node_id"), step_id)
            if node_id:
                forks[node_id] = RunForkState(
                    node_id=node_id, branch_count=_count(attrs.get("branch_count"))
                )
            continue
        node_id = _node_id(attrs.get("join_node_id"), step_id)
        if not node_id:
            continue
        if kind == EventKind.GRAPH_JOIN_ARRIVAL:
            joins[node_id] = RunJoinState(
                node_id=node_id,
                arrived=_count(attrs.get("arrived")),
                expected=_count(attrs.get("expected")),
                complete=False,
            )
        else:
            previous = joins.get(node_id)
            result = attrs.get("result")
            joins[node_id] = RunJoinState(
                node_id=node_id,
                arrived=(previous.arrived if previous else 0)
                or _count(attrs.get("completed")) + _count(attrs.get("failed")),
                expected=previous.expected if previous else 0,
                complete=True,
                result=result if isinstance(result, str) else None,
            )
    return list(forks.values()), list(joins.values())
