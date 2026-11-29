# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The decision node: flow validation and the decision routes.

A decision node pauses a run like an approval node, but the person picks one
of the node's options. Each option is an outcome (``case:<id>``) that must be
wired before the flow commits. Its request is an approval request of kind
``decision``: it is answered with ``choose`` and an offered option, never
with approve or reject, and an approval never takes ``choose``.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, FlowDefinition, Run
from apps.api.routers import approvals as approvals_router, runs as runs_router
from apps.api.routers.flows.lifecycle import (
    _control_flow_commit_errors,
    _graph_definition_json,
    validate_flow,
)
from apps.api.schemas import (
    ApprovalDecisionRequest,
    ApprovalRequest as ApprovalRequestSchema,
    CreateApprovalPayload,
    FlowGraphDefinition,
)
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    serialize_flow_definition,
)
from packages.core.enums import ApprovalKind, ApprovalStatus, RunStatus
from tests.tenancy_helpers import org_context_vars, org_ctx

OPTIONS = [
    {"id": "a", "label": "Upgrade now"},
    {"id": "b", "label": "Postpone"},
    {"id": "c", "label": "Roll back"},
]

# ============================================================
# Flow validation
# ============================================================


def _decision_graph(
    decision_overrides: dict | None = None,
    drop_outcomes: set[str] | None = None,
    extra_edges: list[dict] | None = None,
) -> dict:
    decision = {
        "id": "pick",
        "type": "decision",
        "name": "Pick",
        "handler": "control.decision",
        "options": OPTIONS,
        "params": {"title": "What now?"},
    }
    if decision_overrides:
        decision.update(decision_overrides)
    edges = [{"source": "start", "source_outcome": "start", "target": "pick"}]
    for option in OPTIONS:
        outcome = f"case:{option['id']}"
        if outcome not in (drop_outcomes or set()):
            edges.append({"source": "pick", "source_outcome": outcome, "target": "end"})
    edges.extend(extra_edges or [])
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            decision,
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": edges,
        "start_node_id": "start",
    }


def _make_flow(db: AsyncSession, graph: dict) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"decision-flow-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db.add(flow)
    return flow


async def _validate(db: AsyncSession, graph: dict):
    flow = _make_flow(db, graph)
    await db.flush()
    return await validate_flow(flow.id, db)


async def test_validate_flow_accepts_decision_node(db_session: AsyncSession):
    validation = await _validate(db_session, _decision_graph())
    assert validation.valid, validation.errors


async def test_validate_flow_rejects_unwired_option(db_session: AsyncSession):
    validation = await _validate(db_session, _decision_graph(drop_outcomes={"case:b"}))
    assert not validation.valid
    assert any("options without an outgoing edge: case:b" in e for e in validation.errors)


async def test_validate_flow_rejects_a_single_option(db_session: AsyncSession):
    graph = _decision_graph(
        decision_overrides={"options": [OPTIONS[0]]}, drop_outcomes={"case:b", "case:c"}
    )
    validation = await _validate(db_session, graph)
    assert not validation.valid
    assert any("at least two options" in e for e in validation.errors)


async def test_validate_flow_rejects_duplicate_option_ids(db_session: AsyncSession):
    options = [*OPTIONS, {"id": "a", "label": "Again"}]
    validation = await _validate(db_session, _decision_graph({"options": options}))
    assert not validation.valid
    assert any("duplicate option id 'a'" in e for e in validation.errors)


async def test_validate_flow_rejects_edge_from_unknown_option(db_session: AsyncSession):
    graph = _decision_graph(
        extra_edges=[{"source": "pick", "source_outcome": "case:ghost", "target": "end"}]
    )
    validation = await _validate(db_session, graph)
    assert not validation.valid
    assert any("has no outcome 'case:ghost'" in e for e in validation.errors)


async def test_validate_flow_accepts_wired_expired_outcome(db_session: AsyncSession):
    graph = _decision_graph(
        extra_edges=[{"source": "pick", "source_outcome": "expired", "target": "end"}]
    )
    validation = await _validate(db_session, graph)
    assert validation.valid, validation.errors


def test_graph_schema_refuses_bad_option_ids_and_too_many_options() -> None:
    with pytest.raises(ValidationError):
        FlowGraphDefinition.model_validate(
            _decision_graph({"options": [{"id": "1bad", "label": "x"}, OPTIONS[1]]})
        )
    many = [{"id": f"o{i}", "label": f"Option {i}"} for i in range(21)]
    with pytest.raises(ValidationError):
        FlowGraphDefinition.model_validate(_decision_graph({"options": many}))


def test_save_fills_in_the_decision_handler() -> None:
    graph = _decision_graph()
    graph["nodes"][1].pop("handler")
    dumped = _graph_definition_json(FlowGraphDefinition.model_validate(graph))
    assert dumped is not None
    decision = next(n for n in dumped["nodes"] if n["id"] == "pick")
    assert decision["handler"] == "control.decision"


# ============================================================
# Decision routes
# ============================================================


def _run(org_id) -> Run:
    return Run(
        id=uuid4(),
        name="chosen",
        flow_name="chosen",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.WAITING_APPROVAL,
        org_id=org_id,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
    )


def _request(run: Run, kind: ApprovalKind) -> ApprovalRequest:
    decision = kind == ApprovalKind.DECISION
    return ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="pick",
        title="What now?",
        status=ApprovalStatus.PENDING,
        org_id=run.org_id,
        kind=kind.value,
        meta_json={"options": OPTIONS} if decision else {},
    )


def _alice() -> Principal:
    return Principal(sub="alice-sub", username="alice", realm_roles=["approver"])


def _recording_temporal(signals: list[dict]):
    async def _signal(_name, payload):
        signals.append(payload)

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    return _client


async def _seed(db, org_id, kind: ApprovalKind) -> tuple[Run, ApprovalRequest]:
    run = _run(org_id)
    approval = _request(run, kind)
    db.add_all([run, approval])
    await db.commit()
    return run, approval


async def _decide(route: str, run: Run, approval_id, request, org, db):
    kwargs = {
        "approval_id": approval_id,
        "request": request,
        "principal": _alice(),
        "org": org_ctx(org),
        "background_tasks": BackgroundTasks(),
        "db": db,
    }
    if route == "approvals":
        return await approvals_router.submit_approval_decision(**kwargs)
    return await runs_router.submit_approval_decision(run_id=run.id, **kwargs)


async def _row(db, approval_id) -> ApprovalRequest:
    db.expire_all()
    return (
        await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
    ).scalar_one()


@pytest.fixture
def signals(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    monkeypatch.setattr(approvals_router, "get_temporal_client", _recording_temporal(recorded))
    monkeypatch.setattr(runs_router, "get_temporal_client", _recording_temporal(recorded))
    return recorded


@pytest.mark.parametrize("route", ["approvals", "runs"])
async def test_choosing_an_option_decides_and_signals_it(db_session, default_org, signals, route):
    run, approval = await _seed(db_session, default_org.id, ApprovalKind.DECISION)
    approval_id = approval.id

    with org_context_vars(default_org.id):
        response = await _decide(
            route,
            run,
            approval_id,
            ApprovalDecisionRequest(decision="choose", option="b", comment="next week"),
            default_org,
            db_session,
        )

    assert response.status == ApprovalStatus.DECIDED
    assert response.kind == ApprovalKind.DECISION
    assert response.chosen_option == "b"
    assert [o.id for o in response.options] == ["a", "b", "c"]
    row = await _row(db_session, approval_id)
    assert (row.status, row.chosen_option, row.decided_by) == (ApprovalStatus.DECIDED, "b", "alice")
    assert signals == [
        {
            "approval_id": str(approval_id),
            "decision": "choose",
            "option": "b",
            "option_label": "Postpone",
            "actor": "alice",
            "comment": "next week",
        }
    ]


@pytest.mark.parametrize("route", ["approvals", "runs"])
@pytest.mark.parametrize(
    "request_body",
    [
        {"decision": "approve"},
        {"decision": "reject"},
        {"decision": "choose"},
        {"decision": "choose", "option": "ghost"},
    ],
)
async def test_a_decision_refuses_anything_but_an_offered_option(
    db_session, default_org, signals, route, request_body
):
    run, approval = await _seed(db_session, default_org.id, ApprovalKind.DECISION)
    approval_id = approval.id

    with org_context_vars(default_org.id), pytest.raises(HTTPException) as exc:
        await _decide(
            route,
            run,
            approval_id,
            ApprovalDecisionRequest(**request_body),
            default_org,
            db_session,
        )

    assert exc.value.status_code == 400
    assert signals == []
    assert (await _row(db_session, approval_id)).status == ApprovalStatus.PENDING


@pytest.mark.parametrize("route", ["approvals", "runs"])
@pytest.mark.parametrize(
    "request_body",
    [{"decision": "choose", "option": "a"}, {"decision": "approve", "option": "a"}],
)
async def test_an_approval_refuses_options(db_session, default_org, signals, route, request_body):
    run, approval = await _seed(db_session, default_org.id, ApprovalKind.APPROVAL)
    approval_id = approval.id

    with org_context_vars(default_org.id), pytest.raises(HTTPException) as exc:
        await _decide(
            route,
            run,
            approval_id,
            ApprovalDecisionRequest(**request_body),
            default_org,
            db_session,
        )

    assert exc.value.status_code == 400
    assert signals == []
    assert (await _row(db_session, approval_id)).status == ApprovalStatus.PENDING


async def test_an_approval_still_reads_as_one(db_session, default_org):
    _run_row, approval = await _seed(db_session, default_org.id, ApprovalKind.APPROVAL)
    response = ApprovalRequestSchema.model_validate(await _row(db_session, approval.id))
    assert response.kind == ApprovalKind.APPROVAL
    assert response.options == []
    assert response.chosen_option is None


def test_worker_payload_for_a_decision_needs_options() -> None:
    base = {"step_run_id": str(uuid4()), "step_id": "pick", "title": "What now?"}
    with pytest.raises(ValidationError):
        CreateApprovalPayload.model_validate({**base, "kind": "decision"})
    payload = CreateApprovalPayload.model_validate(
        {**base, "kind": "decision", "meta_json": {"options": OPTIONS}}
    )
    assert payload.kind == ApprovalKind.DECISION
    assert CreateApprovalPayload.model_validate(base).kind == ApprovalKind.APPROVAL


# ============================================================
# YAML serializer
# ============================================================


def test_serializer_roundtrip_keeps_options_and_option_edges() -> None:
    definition = {"version": "2.0", "inputs": {}, "graph": _decision_graph()}

    compact = serialize_flow_definition(definition)
    start = next(n for n in compact["graph"]["nodes"] if n["id"] == "start")
    assert "options" not in start

    hydrated = deserialize_flow_definition(compact)
    pick = next(n for n in hydrated["graph"]["nodes"] if n["id"] == "pick")
    assert pick["options"] == OPTIONS
    outcomes = {e["source_outcome"] for e in hydrated["graph"]["edges"] if e["source"] == "pick"}
    assert outcomes == {"case:a", "case:b", "case:c"}


# ============================================================
# Review follow-ups
# ============================================================


async def test_validate_flow_rejects_option_edge_to_missing_node(db_session: AsyncSession):
    graph = _decision_graph(drop_outcomes={"case:b"})
    graph["edges"].append({"source": "pick", "source_outcome": "case:b", "target": "missing"})
    validation = await _validate(db_session, graph)
    assert not validation.valid
    assert any("options without an outgoing edge: case:b" in e for e in validation.errors)


def test_commit_gate_rejects_option_edge_to_missing_node() -> None:
    graph = _decision_graph(drop_outcomes={"case:b"})
    graph["edges"].append({"source": "pick", "source_outcome": "case:b", "target": "missing"})
    errors = _control_flow_commit_errors({"graph": graph})
    assert any("options without an outgoing edge: case:b" in e for e in errors)


def test_commit_gate_rejects_decision_handler_on_a_step_node() -> None:
    graph = _decision_graph()
    graph["nodes"][1] = {
        "id": "pick",
        "type": "step",
        "name": "Pick",
        "handler": "control.decision",
        "options": OPTIONS,
    }
    errors = _control_flow_commit_errors({"graph": graph})
    assert any("belongs to a decision node" in e for e in errors)


async def test_validate_flow_rejects_decision_handler_on_an_approval_node(
    db_session: AsyncSession,
):
    graph = _decision_graph()
    graph["nodes"][1] = {
        "id": "pick",
        "type": "approval",
        "name": "Pick",
        "handler": "control.decision",
    }
    graph["edges"] = [
        {"source": "start", "source_outcome": "start", "target": "pick"},
        {"source": "pick", "source_outcome": "approved", "target": "end"},
    ]
    validation = await _validate(db_session, graph)
    assert not validation.valid
    assert any("belongs to a decision node" in e for e in validation.errors)


@pytest.mark.parametrize(
    "options",
    [
        [{"id": "1", "label": "Bad id"}, OPTIONS[1]],
        [OPTIONS[0], {"id": "b", "label": "x" * 101}],
        [OPTIONS[0], dict(OPTIONS[0])],
        ["a", "b"],
    ],
)
def test_worker_payload_refuses_options_a_decision_cannot_offer(options) -> None:
    base = {"step_run_id": str(uuid4()), "step_id": "pick", "title": "What now?"}
    with pytest.raises(ValidationError):
        CreateApprovalPayload.model_validate(
            {**base, "kind": "decision", "meta_json": {"options": options}}
        )


async def test_approval_rows_never_expose_options(db_session, default_org):
    run = _run(default_org.id)
    approval = _request(run, ApprovalKind.APPROVAL)
    approval.meta_json = {"options": [{"id": "1", "label": "legacy"}]}
    db_session.add_all([run, approval])
    await db_session.commit()
    response = ApprovalRequestSchema.model_validate(await _row(db_session, approval.id))
    assert response.options == []


def test_a_failed_choice_signal_is_audited_as_decide() -> None:
    from apps.api.services.approval_decisions import ResolvedDecision
    from packages.core.enums import AuditAction

    assert ResolvedDecision(status=ApprovalStatus.DECIDED).audit_action == AuditAction.DECIDE
    assert ResolvedDecision(status=ApprovalStatus.APPROVED).audit_action == AuditAction.APPROVE
    assert ResolvedDecision(status=ApprovalStatus.REJECTED).audit_action == AuditAction.REJECT


def test_default_notification_names_the_choice() -> None:
    from apps.api.services.approval_node_templates import (
        DEFAULT_APPROVAL_NOTIFICATION_BODY_TEMPLATE,
    )

    assert (
        "Choice: {{ approval.chosen_option_label }}" in DEFAULT_APPROVAL_NOTIFICATION_BODY_TEMPLATE
    )
