# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow-version-tied attachment behavior."""

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    FlowAttachment,
    FlowAttachmentVersion,
    FlowDefinition,
    FlowDefinitionVersion,
    Run,
    RunTarget,
    StepRun,
)
from apps.api.routers.flow_interface import (
    _graph_from_definition,
    _load_contract,
    _load_interface_definition,
    validate_interface,
)
from apps.api.routers.flow_versions import get_versioning_info, restore_version
from apps.api.routers.flows import commit_flow, list_flows
from apps.api.routers.internal import get_run_attachments_internal
from apps.api.schemas import (
    FlowCommitRequest,
    InterfaceGraph,
    InterfaceValidateRequest,
    RunCreate,
)
from apps.api.services.runs import build_device_data, create_run_from_request
from packages.core.enums import RunStatus, StepStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX


class _StubPrincipal:
    sub = "test-user-sub"
    username = "testuser"
    realm_roles: list[str] = []
    client_roles: list[str] = []
    groups: list[str] = []

    def has_role(self, role: str) -> bool:
        # The versioning tests exercise storage semantics with definitions
        # that carry nothing gated; admission passes for any principal.
        return False


def _graph_definition() -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "step-1",
                    "type": "step",
                    "handler": "probe.connectivity",
                    "name": "Check connectivity",
                    "params": {},
                },
                {"id": "end", "type": "terminal"},
            ],
            "edges": [
                {
                    "id": "edge-start-step-1",
                    "source": "start",
                    "target": "step-1",
                    "source_outcome": "start",
                },
                {
                    "id": "edge-step-1-end",
                    "source": "step-1",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        },
        "inputs": {},
        "target_roles": [],
    }


@pytest.mark.asyncio
async def test_commit_flow_snapshots_current_draft_attachments(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """Committed flow versions should freeze the draft attachment set."""
    draft_attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/test.py",
        content="print('v1')\n",
        content_hash="1" * 64,
        size_bytes=12,
        created_by="tester",
    )
    db_session.add(draft_attachment)
    await db_session.commit()

    response = await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )

    draft_attachment.content = "print('draft-v2')\n"
    draft_attachment.content_hash = "2" * 64
    draft_attachment.size_bytes = len(draft_attachment.content)
    await db_session.commit()

    result = await db_session.execute(
        select(FlowAttachmentVersion).where(
            FlowAttachmentVersion.flow_id == sample_flow.id,
            FlowAttachmentVersion.version == response.version,
        )
    )
    version_attachments = result.scalars().all()

    assert len(version_attachments) == 1
    assert version_attachments[0].filename == "scripts/test.py"
    assert version_attachments[0].content == "print('v1')\n"


@pytest.mark.asyncio
async def test_restore_version_replaces_draft_attachments_with_version_snapshot(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """Restoring a flow version should restore that version's attachment set into draft."""
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/test.py",
        content="print('stable')\n",
        content_hash="a" * 64,
        size_bytes=16,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()

    await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="stable"),
        db=db_session,
    )

    attachment.content = "print('draft-only-change')\n"
    attachment.content_hash = "b" * 64
    attachment.size_bytes = len(attachment.content)
    db_session.add(
        FlowAttachment(
            id=uuid4(),
            flow_id=sample_flow.id,
            filename="notes.txt",
            content="draft only",
            content_hash="c" * 64,
            size_bytes=10,
            created_by="tester",
        )
    )
    await db_session.commit()

    await restore_version(
        flow_id=sample_flow.id,
        version=1,
        org=DEFAULT_ORG_CTX,
        principal=_StubPrincipal(),
        db=db_session,
    )

    result = await db_session.execute(
        select(FlowAttachment)
        .where(FlowAttachment.flow_id == sample_flow.id)
        .order_by(FlowAttachment.filename.asc())
    )
    draft_attachments = result.scalars().all()

    assert [attachment.filename for attachment in draft_attachments] == ["scripts/test.py"]
    assert draft_attachments[0].content == "print('stable')\n"


@pytest.mark.asyncio
async def test_get_run_attachments_internal_reads_pinned_version_files(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """A run pinned to a committed flow version must resolve that version's files."""
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/test.py",
        content="print('v1')\n",
        content_hash="d" * 64,
        size_bytes=12,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()

    await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )

    attachment.content = "print('draft-v2')\n"
    attachment.content_hash = "e" * 64
    attachment.size_bytes = len(attachment.content)
    await db_session.commit()

    run = Run(
        id=uuid4(),
        name="Pinned run",
        flow_id=sample_flow.id,
        flow_version=sample_flow.version,
        flow_name=sample_flow.name,
        flow_definition_version=1,
        workflow_id=f"test-workflow-{uuid4().hex[:8]}",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
    )
    db_session.add(run)
    await db_session.commit()

    attachments = await get_run_attachments_internal(run_id=run.id, db=db_session)

    assert [(attachment.filename, attachment.content) for attachment in attachments] == [
        ("scripts/test.py", "print('v1')\n")
    ]


@pytest.mark.asyncio
async def test_versioning_info_is_dirty_when_attachments_change_without_graph_changes(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """Attachment-only draft edits must still mark the flow as dirty."""
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/test.py",
        content="print('v1')\n",
        content_hash="f" * 64,
        size_bytes=12,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()

    await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )

    attachment.content = "print('draft-v2')\n"
    attachment.content_hash = "9" * 64
    attachment.size_bytes = len(attachment.content)
    await db_session.commit()

    versioning_info = await get_versioning_info(
        flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session
    )

    assert versioning_info.is_dirty is True
    assert versioning_info.draft_hash != versioning_info.committed_hash


@pytest.mark.asyncio
async def test_saving_a_flow_committed_on_1_0_as_it_is_leaves_it_committed(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """1.0 stored nodes without ``transport``; a save today writes it as null."""
    sample_flow.definition_json = _graph_definition()
    await db_session.commit()
    await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )
    definition = copy.deepcopy(sample_flow.definition_json)
    for node in definition["graph"]["nodes"]:
        node["transport"] = None
    sample_flow.definition_json = definition
    await db_session.commit()

    info = await get_versioning_info(flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert info.is_dirty is False

    definition = copy.deepcopy(definition)
    definition["graph"]["nodes"][1]["transport"] = "netmiko"
    sample_flow.definition_json = definition
    await db_session.commit()

    info = await get_versioning_info(flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert info.is_dirty is True


@pytest.mark.asyncio
async def test_versioning_info_marks_never_committed_flow_as_dirty(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """Never-committed flows should still surface as draft/dirty."""
    versioning_info = await get_versioning_info(
        flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session
    )

    assert versioning_info.committed_version is None
    assert versioning_info.committed_hash is None
    assert versioning_info.draft_hash is not None
    assert versioning_info.is_dirty is True


@pytest.mark.asyncio
async def test_list_flows_marks_never_committed_flow_as_draft(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """List view should reflect never-committed flows as draft."""
    flows = await list_flows(db=db_session)
    listed_flow = next(flow for flow in flows if flow.id == sample_flow.id)

    assert listed_flow.has_draft_changes is True


@pytest.mark.asyncio
async def test_list_flows_marks_attachment_only_changes_as_draft(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """List view should use attachment-aware dirty detection, not timestamps alone."""
    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/test.py",
        content="print('v1')\n",
        content_hash="1" * 64,
        size_bytes=12,
        created_by="tester",
    )
    db_session.add(attachment)
    await db_session.commit()

    await commit_flow(
        flow_id=sample_flow.id,
        principal=_StubPrincipal(),
        request=FlowCommitRequest(message="v1"),
        db=db_session,
    )

    attachment.content = "print('draft-v2')\n"
    attachment.content_hash = "2" * 64
    attachment.size_bytes = len(attachment.content)
    await db_session.commit()

    flows = await list_flows(db=db_session)
    listed_flow = next(flow for flow in flows if flow.id == sample_flow.id)

    assert listed_flow.committed_version == 1
    assert listed_flow.has_draft_changes is True


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_uncommitted_flows(
    db_session: AsyncSession,
) -> None:
    """New runs must be pinned to a committed flow version."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Draft Only Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=None,
    )
    db_session.add(flow)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Flow has no committed version. Commit the flow first."


@pytest.mark.asyncio
async def test_create_run_from_request_uses_current_committed_version(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful runs should always persist the committed version they executed."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Committed Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    response = await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
        created_by="tester",
    )

    run = await db_session.get(Run, response.run_id)

    assert run is not None
    assert run.flow_definition_version == 1


@pytest.mark.asyncio
async def test_create_run_from_request_requires_required_target_field(
    db_session: AsyncSession,
) -> None:
    interface_definition = {
        **_graph_definition(),
        "form": {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Targets"},
                },
                {
                    "id": "dev1",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "primary_device",
                        "field_type": "inventory.device",
                        "label": "Primary device",
                        "required": True,
                        "config": {
                            "role": "primary",
                            "option_source": {"kind": "inventory.devices"},
                        },
                    },
                },
            ],
            "edges": [],
        },
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Required target flow",
        definition_json=interface_definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=interface_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert "Required target field 'primary_device'" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_invalid_target_uuid_in_params(
    db_session: AsyncSession,
) -> None:
    interface_definition = {
        **_graph_definition(),
        "form": {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Targets"},
                },
                {
                    "id": "dev1",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "primary_device",
                        "field_type": "inventory.device",
                        "label": "Primary device",
                        "required": True,
                        "config": {
                            "role": "primary",
                            "option_source": {"kind": "inventory.devices"},
                        },
                    },
                },
            ],
            "edges": [],
        },
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Invalid target flow",
        definition_json=interface_definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=interface_definition,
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
                name=None,
                related_targets={},
                params={"primary_device": ["not-a-uuid"]},
            ),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert "Invalid device id" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_run_from_request_uses_empty_authored_interface_graph_not_legacy_inputs(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {
        **_graph_definition(),
        "inputs": {"hostname": {"type": "string", "required": True}},
        "form": {},
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Empty authored interface",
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

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            return SimpleNamespace(result_run_id="temporal-run-empty-interface")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    response = await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
        created_by="tester",
    )

    run = await db_session.get(Run, response.run_id)

    assert run is not None
    assert run.resolved_inputs_json == {}


def test_build_device_data_keeps_access_refs_nested() -> None:
    """Worker payload exposes access refs only through access_config."""
    device = Device(
        id=uuid4(),
        name="edge-1",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        platform="ios-xe",
        access_config={
            "ssh": {
                "username_ref": "{{ secret('vault://edge/user') }}",
                "password_ref": "{{ secret('vault://edge/pass') }}",
                "private_key_ref": "{{ file('edge_key') }}",
            },
            "enable": {"password_ref": "{{ secret('vault://edge/enable') }}"},
        },
        tags={},
        descriptive={},
        tags_local={},
    )

    payload = build_device_data(device)

    assert payload["access_config"] == device.access_config
    assert "ssh_username_ref" not in payload
    assert "ssh_password_ref" not in payload
    assert "ssh_private_key_ref" not in payload
    assert "enable_password_ref" not in payload


@pytest.mark.asyncio
async def test_create_run_from_request_persists_custom_related_target_role(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Related target provenance must preserve arbitrary user-defined role strings."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Custom Role Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    device = Device(
        id=uuid4(),
        name="customer-edge-1",
        mgmt_host="192.0.2.20",
        mgmt_port=22,
        platform="ios-xe",
        access_config={},
        tags={},
        descriptive={},
        tags_local={},
    )
    db_session.add_all([flow, version, device])
    await db_session.commit()

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            return SimpleNamespace(result_run_id="temporal-run-custom-role")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    response = await create_run_from_request(
        db_session,
        RunCreate(
            flow_id=flow.id,
            name=None,
            related_targets={"customer_edge": [device.id]},
            params={},
        ),
        created_by="tester",
    )

    target = (
        await db_session.execute(select(RunTarget).where(RunTarget.run_id == response.run_id))
    ).scalar_one()

    assert target.target_role == "customer_edge"
    assert target.attrs == {"source": "related_targets"}


@pytest.mark.asyncio
async def test_create_run_from_request_skips_step_target_resolution_for_role_only_selectors(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Role-only step selectors should defer to the worker's role-based fallback.

    The API target resolver does tag-based lookups; if a step's only selector is
    ``{type: role, role: X}`` and the device for role X is supplied at run time
    via ``related_targets`` (not tagged), the API must NOT populate an empty
    ``step_targets_resolved`` entry — otherwise the worker treats it as an
    explicit empty resolution and the step fails with "No target devices
    configured".
    """
    role_only_definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "step-1",
                    "type": "step",
                    "handler": "probe.connectivity",
                    "name": "TCP/22 check",
                    "params": {},
                    "target_selectors": [{"type": "role", "role": "default"}],
                },
                {"id": "end", "type": "terminal"},
            ],
            "edges": [
                {
                    "id": "edge-start-step-1",
                    "source": "start",
                    "target": "step-1",
                    "source_outcome": "start",
                },
                {
                    "id": "edge-step-1-end",
                    "source": "step-1",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        },
        "inputs": {},
        "target_roles": [],
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="Role Only Flow",
        definition_json=role_only_definition,
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=role_only_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    device = Device(
        id=uuid4(),
        name="cml-switch",
        mgmt_host="192.0.2.50",
        mgmt_port=22,
        platform="ios-xe",
        access_config={},
        tags={},
        descriptive={},
        tags_local={},
    )
    db_session.add_all([flow, version, device])
    await db_session.commit()

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            return SimpleNamespace(result_run_id="temporal-run-role-only")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    response = await create_run_from_request(
        db_session,
        RunCreate(
            flow_id=flow.id,
            name=None,
            related_targets={"default": [device.id]},
            params={},
        ),
        created_by="tester",
    )

    run = (await db_session.execute(select(Run).where(Run.id == response.run_id))).scalar_one()
    # Role-only step must NOT appear in step_targets_resolved — the worker
    # falls back to target_devices_by_role["default"] from related_targets.
    assert "step-1" not in run.step_targets_resolved_json


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_unknown_related_targets(
    db_session: AsyncSession,
) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="Unknown Target Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    missing_device_id = uuid4()
    db_session.add_all([flow, version])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(
                flow_id=flow.id,
                name=None,
                related_targets={"peer": [missing_device_id]},
                params={},
            ),
            created_by="tester",
        )

    assert exc_info.value.status_code == 400
    assert str(missing_device_id) in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_run_from_request_reuses_existing_child_run_for_same_parent_step(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step_run])
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    first = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=1, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )
    second = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=1, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    matching_runs = (
        (await db_session.execute(select(Run).where(Run.parent_step_run_id == parent_step_run.id)))
        .scalars()
        .all()
    )

    assert first.run_id == second.run_id
    assert first.workflow_id == second.workflow_id
    assert len(matching_runs) == 1
    assert start_calls == [first.workflow_id]


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_child_run_replay_when_params_drift(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step_run])
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    await create_run_from_request(
        db_session,
        RunCreate(
            flow_id=child_flow.id,
            version=1,
            name=None,
            related_targets={},
            params={"change_ticket": "CHG-100"},
        ),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(
                flow_id=child_flow.id,
                version=1,
                name=None,
                related_targets={},
                params={"change_ticket": "CHG-200"},
            ),
            created_by="tester",
            parent_run_id=parent_run.id,
            parent_step_run_id=parent_step_run.id,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "parent_step_run_id already belongs to a different child run"
    assert start_calls == [start_calls[0]]


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_child_run_replay_when_related_targets_drift(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    first_device = Device(
        id=uuid4(),
        name="router-a",
        mgmt_host="192.0.2.61",
    )
    second_device = Device(
        id=uuid4(),
        name="router-b",
        mgmt_host="192.0.2.62",
    )
    db_session.add_all(
        [
            parent_flow,
            child_flow,
            child_version,
            parent_run,
            parent_step_run,
            first_device,
            second_device,
        ]
    )
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    await create_run_from_request(
        db_session,
        RunCreate(
            flow_id=child_flow.id,
            version=1,
            name=None,
            related_targets={"default": [first_device.id]},
            params={},
        ),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(
                flow_id=child_flow.id,
                version=1,
                name=None,
                related_targets={"default": [second_device.id]},
                params={},
            ),
            created_by="tester",
            parent_run_id=parent_run.id,
            parent_step_run_id=parent_step_run.id,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "parent_step_run_id already belongs to a different child run"
    assert start_calls == [start_calls[0]]


@pytest.mark.asyncio
async def test_create_run_from_request_reuses_latest_child_run_after_child_commit(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step_run])
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    first = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=None, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    child_flow.committed_version = 2
    child_flow.version = 2
    db_session.add(
        FlowDefinitionVersion(
            id=uuid4(),
            flow_id=child_flow.id,
            version=2,
            definition_json=_graph_definition(),
            schema_version=2,
            message="v2",
            created_by="tester",
        )
    )
    await db_session.commit()

    second = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=None, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    assert first.run_id == second.run_id
    assert first.workflow_id == second.workflow_id
    assert start_calls == [first.workflow_id]


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_pinned_child_run_replay_after_child_commit(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step_run])
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    first = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=1, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    child_flow.committed_version = 2
    child_flow.version = 2
    db_session.add(
        FlowDefinitionVersion(
            id=uuid4(),
            flow_id=child_flow.id,
            version=2,
            definition_json=_graph_definition(),
            schema_version=2,
            message="v2",
            created_by="tester",
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=child_flow.id, version=2, name=None, related_targets={}, params={}),
            created_by="tester",
            parent_run_id=parent_run.id,
            parent_step_run_id=parent_step_run.id,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "parent_step_run_id already belongs to a different child run"
    assert start_calls == [first.workflow_id]


@pytest.mark.asyncio
async def test_create_run_from_request_reuses_existing_child_run_after_child_flow_delete(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=parent_flow.version,
        flow_name=parent_flow.name,
        flow_definition_version=1,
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
    parent_step_run = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch-child",
        name="Launch child",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.SUCCESS,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step_run])
    await db_session.commit()

    start_calls: list[str] = []

    class _FakeTemporalClient:
        async def start_workflow(self, *args, **kwargs):
            start_calls.append(kwargs["id"])
            return SimpleNamespace(result_run_id="temporal-child-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

    first = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=None, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    child_flow.deleted_at = datetime.now(UTC)
    await db_session.commit()

    second = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id, version=None, name=None, related_targets={}, params={}),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
    )

    assert first.run_id == second.run_id
    assert first.workflow_id == second.workflow_id
    assert start_calls == [first.workflow_id]


@pytest.mark.asyncio
async def test_create_run_from_request_rejects_orphan_parent_step_run_id(
    db_session: AsyncSession,
) -> None:
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    db_session.add(child_flow)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=child_flow.id, version=1, name=None, related_targets={}, params={}),
            created_by="tester",
            parent_step_run_id=uuid4(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "parent_run_id is required when parent_step_run_id is provided"


@pytest.mark.asyncio
async def test_get_run_attachments_internal_returns_404_when_version_is_missing(
    db_session: AsyncSession,
    sample_flow,
) -> None:
    """Runs pinned to a missing flow version should fail loudly."""
    run = Run(
        id=uuid4(),
        name="Broken run",
        flow_id=sample_flow.id,
        flow_version=sample_flow.version,
        flow_name=sample_flow.name,
        flow_definition_version=99,
        workflow_id=f"test-workflow-{uuid4().hex[:8]}",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
    )
    db_session.add(run)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await get_run_attachments_internal(run_id=run.id, db=db_session)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Flow version not found for run"


@pytest.mark.asyncio
async def test_load_interface_definition_uses_requested_version(
    db_session: AsyncSession,
) -> None:
    version_one_definition = {
        **_graph_definition(),
        "form": {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Section"},
                },
                {
                    "id": "field-v1",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "hostname",
                        "field_type": "core.text",
                        "label": "Hostname",
                    },
                },
            ],
            "edges": [],
        },
    }
    version_two_definition = {
        **_graph_definition(),
        "form": {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Section"},
                },
                {
                    "id": "field-v2",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "site_code",
                        "field_type": "core.text",
                        "label": "Site code",
                    },
                },
            ],
            "edges": [],
        },
    }

    flow = FlowDefinition(
        id=uuid4(),
        name="Versioned interface flow",
        definition_json=version_two_definition,
        version=2,
        committed_version=2,
    )
    db_session.add_all(
        [
            flow,
            FlowDefinitionVersion(
                id=uuid4(),
                flow_id=flow.id,
                version=1,
                definition_json=version_one_definition,
                schema_version=2,
                message="v1",
                created_by="tester",
            ),
            FlowDefinitionVersion(
                id=uuid4(),
                flow_id=flow.id,
                version=2,
                definition_json=version_two_definition,
                schema_version=2,
                message="v2",
                created_by="tester",
            ),
        ]
    )
    await db_session.commit()

    selected_definition = await _load_interface_definition(db_session, flow, version=1)
    contract = _load_contract(selected_definition)

    assert contract is not None
    assert set(contract.fields.keys()) == {"hostname"}


@pytest.mark.asyncio
async def test_load_interface_definition_rejects_missing_version(
    db_session: AsyncSession,
) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="Missing version flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await _load_interface_definition(db_session, flow, version=99)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Version 99 not found"


def test_graph_from_definition_treats_present_empty_interface_graph_as_authored() -> None:
    graph = _graph_from_definition(
        {
            **_graph_definition(),
            "inputs": {"legacy_hostname": {"type": "string", "required": True}},
            "form": {},
        }
    )

    assert graph.nodes == []
    assert graph.edges == []


@pytest.mark.asyncio
async def test_validate_interface_returns_compiled_contract_for_valid_unsaved_graph(
    db_session: AsyncSession,
) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="Validate interface flow",
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await validate_interface(
        flow_id=flow.id,
        principal=_StubPrincipal(),
        body=InterfaceValidateRequest(
            graph=InterfaceGraph.model_validate(
                {
                    "nodes": [
                        {
                            "id": "sec1",
                            "kind": "section",
                            "position_x": 0,
                            "position_y": 0,
                            "data": {"label": "Section"},
                        },
                        {
                            "id": "field1",
                            "kind": "field",
                            "parent_id": "sec1",
                            "position_x": 10,
                            "position_y": 10,
                            "data": {
                                "field_id": "hostname",
                                "field_type": "core.text",
                                "label": "Hostname",
                            },
                        },
                    ],
                    "edges": [],
                }
            )
        ),
        db=db_session,
    )

    assert response.valid is True
    assert response.compiled_contract is not None
    assert set(response.compiled_contract.fields.keys()) == {"hostname"}
