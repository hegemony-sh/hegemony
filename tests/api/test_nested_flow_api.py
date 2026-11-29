# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression tests for nested-flow API behavior."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    ApprovalRequest,
    Device,
    FlowDefinition,
    FlowDefinitionVersion,
    Run,
    StepRun,
)
from apps.api.routers.flows import lifecycle
from apps.api.routers.flows.lifecycle import get_flow_launch_contract, validate_flow
from apps.api.routers.internal import cancel_run_internal
from apps.api.schemas import RunCreate
from apps.api.services.runs import create_run_from_request
from packages.core.enums import ApprovalStatus, RunStatus, StepStatus


def _device_interface_graph(*, field_id: str, role: str) -> dict:
    return {
        "nodes": [
            {
                "id": "section-1",
                "kind": "section",
                "position_x": 0,
                "position_y": 0,
                "data": {"label": "Targets"},
            },
            {
                "id": f"field-{field_id}",
                "kind": "field",
                "parent_id": "section-1",
                "position_x": 10,
                "position_y": 10,
                "data": {
                    "field_id": field_id,
                    "field_type": "inventory.device",
                    "label": field_id,
                    "required": True,
                    "config": {
                        "role": role,
                        "option_source": {"kind": "inventory.devices"},
                    },
                },
            },
        ],
        "edges": [],
    }


@pytest.mark.asyncio
async def test_validate_flow_rejects_unknown_parent_target_role_mapping(
    db_session: AsyncSession,
) -> None:
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "form": _device_interface_graph(field_id="child_device", role="child_device"),
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "version": 1,
                            "field_mappings": {},
                            "target_mappings": {
                                "child_device": {
                                    "mode": "parent_role",
                                    "parent_role_id": "missing_parent",
                                }
                            },
                        },
                    },
                    {"id": "end", "type": "terminal"},
                ],
                "edges": [
                    {
                        "id": "edge-start-child",
                        "source": "start",
                        "target": "launch-child",
                        "source_outcome": "start",
                    },
                    {
                        "id": "edge-child-end",
                        "source": "launch-child",
                        "target": "end",
                        "source_outcome": "success",
                    },
                ],
            },
            "form": _device_interface_graph(field_id="parent_device", role="parent_device"),
        },
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)

    assert validation.valid is False
    assert any("undefined parent role 'missing_parent'" in error for error in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_allows_run_flow_latest_version(
    db_session: AsyncSession,
) -> None:
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "form": {"nodes": [], "edges": []},
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Latest Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Latest Parent Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "wait_for_completion": True,
                            "field_mappings": {},
                            "target_mappings": {},
                        },
                    },
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [
                    {
                        "id": "edge-start-child",
                        "source": "start",
                        "target": "launch-child",
                        "source_outcome": "start",
                    },
                    {
                        "id": "edge-child-end",
                        "source": "launch-child",
                        "target": "end",
                        "source_outcome": "success",
                    },
                ],
            },
            "form": {"nodes": [], "edges": []},
        },
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)

    assert validation.valid is True
    assert validation.errors == []


@pytest.mark.asyncio
async def test_validate_flow_rejects_indirect_run_flow_cycle(
    db_session: AsyncSession,
) -> None:
    parent_flow_id = uuid4()
    child_definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "launch-parent",
                    "type": "step",
                    "name": "Launch Parent",
                    "handler": "flow.run",
                    "params": {
                        "flow_id": str(parent_flow_id),
                        "wait_for_completion": True,
                        "field_mappings": {},
                        "target_mappings": {},
                    },
                },
                {"id": "end", "type": "terminal", "name": "End"},
            ],
            "edges": [
                {
                    "id": "edge-start-parent",
                    "source": "start",
                    "target": "launch-parent",
                    "source_outcome": "start",
                },
                {
                    "id": "edge-parent-end",
                    "source": "launch-parent",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        },
        "form": {"nodes": [], "edges": []},
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=parent_flow_id,
        name="Parent Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "wait_for_completion": True,
                            "field_mappings": {},
                            "target_mappings": {},
                        },
                    },
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [
                    {
                        "id": "edge-start-child",
                        "source": "start",
                        "target": "launch-child",
                        "source_outcome": "start",
                    },
                    {
                        "id": "edge-child-end",
                        "source": "launch-child",
                        "target": "end",
                        "source_outcome": "success",
                    },
                ],
            },
            "form": {"nodes": [], "edges": []},
        },
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)

    assert validation.valid is False
    assert any("indirect nested-flow cycle" in error for error in validation.errors)


@pytest.mark.asyncio
async def test_get_flow_launch_contract_returns_400_for_invalid_output_definition(
    db_session: AsyncSession,
) -> None:
    definition = {
        "graph": {"nodes": [], "edges": []},
        "form": {"nodes": [], "edges": []},
        "outputs": {
            "leak": {
                "label": "Leak",
                "type": "string",
                "expression": "{{ secret ('vault://demo/path') }}",
            }
        },
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Broken Output Flow",
        definition_json=definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await get_flow_launch_contract(flow.id, version=1, db=db_session)

    assert exc_info.value.status_code == 400
    assert "Flow output 'leak' is invalid" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_cancel_run_internal_preserves_status_when_temporal_cancel_fails(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(
        id=uuid4(),
        name="Child Run",
        flow_id=None,
        flow_version=1,
        flow_name="Child Flow",
        workflow_id=f"child-workflow-{uuid4().hex[:8]}",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        submitted_inputs_json={},
        resolved_inputs_snapshot_json={},
        step_targets_resolved_json={},
        params_json={},
    )
    db_session.add(run)
    await db_session.commit()

    class _FakeHandle:
        async def cancel(self):
            raise RuntimeError("temporal unavailable")

    class _FakeClient:
        def get_workflow_handle(self, workflow_id: str) -> _FakeHandle:
            assert workflow_id == run.workflow_id
            return _FakeHandle()

    async def _fake_get_temporal_client() -> _FakeClient:
        return _FakeClient()

    monkeypatch.setattr("apps.api.routers.internal.get_temporal_client", _fake_get_temporal_client)

    with pytest.raises(HTTPException) as exc_info:
        await cancel_run_internal(run.id, db=db_session)

    await db_session.refresh(run)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Failed to request Temporal cancellation"
    assert run.status == RunStatus.PENDING
    assert run.finished_at is None


@pytest.mark.asyncio
async def test_cancel_run_internal_cancels_pending_approvals(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step_run_id = uuid4()
    run = Run(
        id=uuid4(),
        name="Child Run",
        flow_id=None,
        flow_version=1,
        flow_name="Child Flow",
        workflow_id=f"child-workflow-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        submitted_inputs_json={},
        resolved_inputs_snapshot_json={},
        step_targets_resolved_json={},
        params_json={},
    )
    step_run = StepRun(
        id=step_run_id,
        run_id=run.id,
        step_id="approval-gate",
        execution_key="approval-gate_1",
        name="Approve child run",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="control.approval",
        sequence=0,
        status=StepStatus.RUNNING,
        max_attempts=1,
    )
    approval = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_run_id=step_run_id,
        step_id="approval-gate",
        title="Approve child run",
        message="Continue?",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    db_session.add_all([run, step_run, approval])
    await db_session.commit()

    class _FakeHandle:
        async def cancel(self):
            return None

    class _FakeClient:
        def get_workflow_handle(self, workflow_id: str) -> _FakeHandle:
            assert workflow_id == run.workflow_id
            return _FakeHandle()

    async def _fake_get_temporal_client() -> _FakeClient:
        return _FakeClient()

    monkeypatch.setattr("apps.api.routers.internal.get_temporal_client", _fake_get_temporal_client)

    response = await cancel_run_internal(run.id, db=db_session)

    await db_session.refresh(run)
    await db_session.refresh(approval)
    await db_session.refresh(step_run)

    assert response == {"status": RunStatus.CANCELLED.value, "run_id": str(run.id)}
    assert run.status == RunStatus.CANCELLED
    assert run.finished_at is not None
    assert approval.status == ApprovalStatus.CANCELLED
    assert approval.decided_at is not None
    assert step_run.status == StepStatus.CANCELLED
    assert step_run.finished_at is not None


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_unknown_form_target_device_id(
    db_session: AsyncSession,
) -> None:
    missing_device_id = uuid4()
    definition = {
        "graph": {"nodes": [], "edges": []},
        "form": _device_interface_graph(
            field_id="child_device",
            role="child_device",
        ),
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(
                flow_id=flow.id,
                version=1,
                name=None,
                related_targets={},
                params={"child_device": str(missing_device_id)},
            ),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert "related_targets contains unknown device IDs" in exc_info.value.detail
    assert str(missing_device_id) in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_run_from_request_treats_a_soft_deleted_device_as_unknown(
    db_session: AsyncSession,
) -> None:
    """A deleted device is not a target, by UUID any more than by provider reference."""
    device = Device(
        id=uuid4(),
        name="gone-1",
        hostname="gone-1",
        mgmt_host="192.0.2.77",
        platform="ios-xe",
        provider_id="local",
        deleted_at=datetime.now(UTC),
    )
    definition = {
        "graph": {"nodes": [], "edges": []},
        "form": _device_interface_graph(
            field_id="child_device",
            role="child_device",
        ),
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([device, flow, version])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(
                flow_id=flow.id,
                version=1,
                name=None,
                related_targets={},
                params={"child_device": str(device.id)},
            ),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert "related_targets contains unknown device IDs" in exc_info.value.detail
    assert str(device.id) in exc_info.value.detail


def _run_flow_parent_definition(settings: dict) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "launch-child",
                    "type": "step",
                    "name": "Launch Child",
                    "handler": "flow.run",
                    "params": {
                        "wait_for_completion": False,
                        "field_mappings": {},
                        "target_mappings": {},
                        **settings,
                    },
                },
                {"id": "end", "type": "terminal", "name": "End"},
            ],
            "edges": [
                {
                    "id": "edge-start-child",
                    "source": "start",
                    "target": "launch-child",
                    "source_outcome": "start",
                },
                {
                    "id": "edge-child-end",
                    "source": "launch-child",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        },
        "form": {"nodes": [], "edges": []},
    }


@pytest.mark.asyncio
async def test_validate_flow_allows_run_flow_by_name(db_session: AsyncSession) -> None:
    """A name reference to an existing child validates without errors."""
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "form": {"nodes": [], "edges": []},
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Named Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Named Parent Flow",
        definition_json=_run_flow_parent_definition({"flow_name": "Named Child Flow"}),
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)
    assert validation.errors == []


@pytest.mark.asyncio
async def test_validate_flow_by_name_checks_child_contract(db_session: AsyncSession) -> None:
    """A RESOLVED name reference gets the same mapping/contract validation as
    an id reference — it must not return early after the self-reference and
    version checks (a broken mapping would otherwise only fail at launch)."""
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "form": _device_interface_graph(field_id="child_device", role="child_device"),
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Named Contract Child",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Named Contract Parent",
        definition_json=_run_flow_parent_definition(
            {
                "flow_name": "Named Contract Child",
                "target_mappings": {
                    "child_device": {"mode": "parent_role", "parent_role_id": "missing_parent"}
                },
            }
        ),
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)
    assert any("undefined parent role 'missing_parent'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_warns_on_unresolved_flow_name(db_session: AsyncSession) -> None:
    """An unresolved name is a warning, not an error — bundles may import the
    parent before the child, and the name binds at launch time."""
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Orphan Parent Flow",
        definition_json=_run_flow_parent_definition({"flow_name": "Not Imported Yet"}),
        version=1,
        committed_version=None,
    )
    db_session.add(parent_flow)
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)
    assert not any("Not Imported Yet" in e for e in validation.errors)
    assert any("resolved when the step runs" in w for w in validation.warnings)


@pytest.mark.asyncio
async def test_validate_flow_rejects_both_flow_id_and_name(db_session: AsyncSession) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Ambiguous Parent Flow",
        definition_json=_run_flow_parent_definition(
            {"flow_id": str(uuid4()), "flow_name": "Some Child"}
        ),
        version=1,
        committed_version=None,
    )
    db_session.add(parent_flow)
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)
    assert any("not both" in e for e in validation.errors)


async def _child_run_name_fixture(db_session: AsyncSession) -> tuple[FlowDefinition, Run]:
    """A resolvable child flow plus the parent run that scopes the lookup."""
    flow = FlowDefinition(
        id=uuid4(),
        name=f"Resolvable Child {uuid4().hex[:8]}",
        definition_json={"graph": {"nodes": [], "edges": []}},
        version=1,
        committed_version=1,
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=None,
        flow_version=1,
        flow_name="Parent Flow",
        workflow_id=f"parent-workflow-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        submitted_inputs_json={},
        resolved_inputs_snapshot_json={},
        step_targets_resolved_json={},
        params_json={},
    )
    db_session.add_all([flow, parent_run])
    await db_session.commit()
    return flow, parent_run


@pytest.mark.asyncio
async def test_create_child_run_internal_resolves_flow_name(
    db_session: AsyncSession, monkeypatch
) -> None:
    """flow_name resolves to the newest non-deleted flow before run creation."""
    from apps.api.routers import internal as internal_mod
    from apps.api.routers.internal import CreateChildRunInternalRequest, create_child_run_internal

    flow, parent_run = await _child_run_name_fixture(db_session)
    captured: dict = {}

    async def fake_create(db, request, **kwargs):
        captured["flow_id"] = request.flow_id
        return {"run_id": "r", "workflow_id": "w"}

    monkeypatch.setattr(internal_mod, "create_run_from_request", fake_create)

    await create_child_run_internal(
        CreateChildRunInternalRequest(
            flow_name=flow.name,
            parent_run_id=parent_run.id,
            parent_step_run_id=uuid4(),
        ),
        db=db_session,
    )
    assert captured["flow_id"] == flow.id


@pytest.mark.asyncio
async def test_create_child_run_internal_unknown_name_404(db_session: AsyncSession) -> None:
    from apps.api.routers.internal import CreateChildRunInternalRequest, create_child_run_internal

    _flow, parent_run = await _child_run_name_fixture(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await create_child_run_internal(
            CreateChildRunInternalRequest(
                flow_name="No Such Flow",
                parent_run_id=parent_run.id,
                parent_step_run_id=uuid4(),
            ),
            db=db_session,
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_create_child_run_internal_unknown_parent_run_404(
    db_session: AsyncSession,
) -> None:
    """Name resolution is scoped by the parent run's org, so the parent run
    must exist before any flow lookup happens."""
    from apps.api.routers.internal import CreateChildRunInternalRequest, create_child_run_internal

    flow, _parent_run = await _child_run_name_fixture(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await create_child_run_internal(
            CreateChildRunInternalRequest(
                flow_name=flow.name,
                parent_run_id=uuid4(),
                parent_step_run_id=uuid4(),
            ),
            db=db_session,
        )
    assert exc_info.value.status_code == 404
    assert "Parent run" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_child_run_internal_both_refs_400(db_session: AsyncSession) -> None:
    from apps.api.routers.internal import CreateChildRunInternalRequest, create_child_run_internal

    flow, parent_run = await _child_run_name_fixture(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await create_child_run_internal(
            CreateChildRunInternalRequest(
                flow_id=flow.id,
                flow_name=flow.name,
                parent_run_id=parent_run.id,
                parent_step_run_id=uuid4(),
            ),
            db=db_session,
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_create_child_run_internal_neither_ref_400(db_session: AsyncSession) -> None:
    from apps.api.routers.internal import CreateChildRunInternalRequest, create_child_run_internal

    with pytest.raises(HTTPException) as exc_info:
        await create_child_run_internal(
            CreateChildRunInternalRequest(
                parent_run_id=uuid4(),
                parent_step_run_id=uuid4(),
            ),
            db=db_session,
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_a_child_that_refuses_manual_runs_still_validates_and_runs(
    db_session: AsyncSession,
) -> None:
    """The case the manual-run switch exists for.

    A subflow is exactly the flow an author closes to hand-started runs, so its
    parent must keep validating *and* keep being able to launch it. If the gate
    reached nested runs, a closed subflow would break every parent that calls
    it - which is the opposite of the point.
    """
    from packages.core.enums import RunTriggerSource

    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "form": {"nodes": [], "edges": []},
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Closed Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
        manual_runs_enabled=False,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Of Closed Child",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "wait_for_completion": True,
                            "field_mappings": {},
                            "target_mappings": {},
                        },
                    },
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [
                    {
                        "id": "edge-start-child",
                        "source": "start",
                        "target": "launch-child",
                        "source_outcome": "start",
                    },
                    {
                        "id": "edge-child-end",
                        "source": "launch-child",
                        "target": "end",
                        "source_outcome": "success",
                    },
                ],
            },
            "form": {"nodes": [], "edges": []},
        },
        version=1,
        committed_version=None,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    validation = await validate_flow(parent_flow.id, db=db_session)
    assert validation.valid is True
    assert validation.errors == []

    # And the child still passes admission as a nested run. Asserted against the
    # gate itself rather than through create_run_from_request: the full path
    # needs a Temporal server, and swallowing whatever it failed on afterwards
    # would make this pass whether the gate ran or not. That the FLOW source
    # actually reaches the gate from the real service is covered by
    # tests/api/test_manual_run_policy.py.
    from apps.api.services.manual_run_policy import enforce_manual_run_allowed

    enforce_manual_run_allowed(child_flow, trigger_source=RunTriggerSource.FLOW)


def _run_flow_definition(*children: tuple[object, int | None]) -> dict:
    """A definition whose graph runs each ``(flow_id, version)`` child in turn."""
    nodes: list[dict] = [{"id": "start", "type": "start", "name": "Start"}]
    edges: list[dict] = []
    previous = "start"
    outcome = "start"
    for index, (child_id, version) in enumerate(children):
        params: dict = {"flow_id": str(child_id), "field_mappings": {}, "target_mappings": {}}
        if version is not None:
            params["version"] = version
        node_id = f"run-{index}"
        nodes.append(
            {
                "id": node_id,
                "type": "step",
                "name": node_id,
                "handler": "flow.run",
                "params": params,
            }
        )
        edges.append(
            {"id": f"e-{index}", "source": previous, "target": node_id, "source_outcome": outcome}
        )
        previous, outcome = node_id, "success"
    nodes.append({"id": "end", "type": "terminal", "name": "End"})
    edges.append({"id": "e-end", "source": previous, "target": "end", "source_outcome": outcome})
    return {"graph": {"nodes": nodes, "edges": edges}, "form": {"nodes": [], "edges": []}}


def _committed_flow(
    flow_id: object, name: str, versions: list[dict]
) -> list[FlowDefinition | FlowDefinitionVersion]:
    flow = FlowDefinition(
        id=flow_id,
        name=name,
        definition_json=versions[-1],
        version=len(versions),
        committed_version=len(versions),
    )
    records: list[FlowDefinition | FlowDefinitionVersion] = [flow]
    for number, definition in enumerate(versions, start=1):
        records.append(
            FlowDefinitionVersion(
                id=uuid4(),
                flow_id=flow_id,
                version=number,
                definition_json=definition,
                schema_version=2,
                message=f"v{number}",
                created_by="tester",
            )
        )
    return records


def _count_nested_flow_lookups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls = [0]
    original = lifecycle._resolve_nested_flow_ref

    async def counting(*args, **kwargs):
        calls[0] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(lifecycle, "_resolve_nested_flow_ref", counting)
    return calls


@pytest.mark.asyncio
async def test_validate_flow_loads_each_shared_nested_flow_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F0..F12, each running F(k+1) three times: without sharing the walk this
    # would revisit the same flows 3^12 times.
    depth = 12
    flow_ids = [uuid4() for _ in range(depth + 1)]
    for index, flow_id in enumerate(flow_ids):
        children = [(flow_ids[index + 1], None)] * 3 if index < depth else []
        db_session.add_all(
            _committed_flow(flow_id, f"Fanout {index}", [_run_flow_definition(*children)])
        )
    await db_session.commit()
    calls = _count_nested_flow_lookups(monkeypatch)

    validation = await validate_flow(flow_ids[0], db=db_session)

    assert not any("nested" in error for error in validation.errors), validation.errors
    assert calls[0] <= depth


@pytest.mark.asyncio
async def test_validate_flow_finds_cycle_through_an_already_checked_flow(
    db_session: AsyncSession,
) -> None:
    # Parent runs X, then G v1. X runs G (latest, v2, a leaf), so X is fully
    # checked first; G v1 runs X again, which loops back to G.
    parent_id, x_id, g_id = uuid4(), uuid4(), uuid4()
    db_session.add_all(_committed_flow(x_id, "X", [_run_flow_definition((g_id, None))]))
    db_session.add_all(
        _committed_flow(g_id, "G", [_run_flow_definition((x_id, None)), _run_flow_definition()])
    )
    db_session.add(
        FlowDefinition(
            id=parent_id,
            name="Parent",
            definition_json=_run_flow_definition((x_id, None), (g_id, 1)),
            version=1,
        )
    )
    await db_session.commit()

    validation = await validate_flow(parent_id, db=db_session)

    cycle_errors = [error for error in validation.errors if "indirect nested-flow cycle" in error]
    assert len(cycle_errors) == 1
    assert "'G'" in cycle_errors[0]


@pytest.mark.asyncio
async def test_validate_flow_reports_nesting_beyond_the_check_budget(
    db_session: AsyncSession,
) -> None:
    depth = lifecycle._NESTED_FLOW_CHECK_MAX_DEPTH + 5
    flow_ids = [uuid4() for _ in range(depth + 1)]
    for index, flow_id in enumerate(flow_ids):
        children = [(flow_ids[index + 1], None)] if index < depth else []
        db_session.add_all(
            _committed_flow(flow_id, f"Chain {index}", [_run_flow_definition(*children)])
        )
    await db_session.commit()

    validation = await validate_flow(flow_ids[0], db=db_session)

    assert validation.valid is False
    assert any("nests too many flows to check for cycles" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_depth_limit_holds_when_a_subtree_was_checked_first(
    db_session: AsyncSession,
) -> None:
    # The parent first runs a flow halfway down a long chain (within the
    # limit), then the chain's head: reusing the checked lower half must still
    # count its levels.
    depth = lifecycle._NESTED_FLOW_CHECK_MAX_DEPTH + 3
    flow_ids = [uuid4() for _ in range(depth + 1)]
    for index, flow_id in enumerate(flow_ids):
        children = [(flow_ids[index + 1], None)] if index < depth else []
        db_session.add_all(
            _committed_flow(flow_id, f"Chain {index}", [_run_flow_definition(*children)])
        )
    parent_id = uuid4()
    db_session.add(
        FlowDefinition(
            id=parent_id,
            name="Parent",
            definition_json=_run_flow_definition((flow_ids[5], None), (flow_ids[0], None)),
            version=1,
        )
    )
    await db_session.commit()

    validation = await validate_flow(parent_id, db=db_session)

    too_large = [e for e in validation.errors if "nests too many flows" in e]
    assert len(too_large) == 1
    assert "'Chain 0'" in too_large[0]
