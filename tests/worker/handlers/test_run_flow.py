# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the flow.run handler."""

import asyncio
from uuid import uuid4

import pytest

from hegemony_steps_flow.run import RunFlowHandler
from tests.conftest import make_handler_context
from tests.handler_fakes import FakeHandlerServices


def _ctx(config, services=None):
    return make_handler_context(
        run_id=str(uuid4()),
        flow_id=str(uuid4()),
        step_run_id=str(uuid4()),
        step_id="launch_child",
        phase="EXECUTE",
        kind="ACTION",
        flow_name="Parent",
        run_name="parent-run",
        target_devices_by_role={
            "parent_device": [
                {
                    "id": str(uuid4()),
                    "name": "leaf-1",
                }
            ]
        },
        config=config,
        services=services or FakeHandlerServices(),
    )


def _config(**overrides):
    config = {
        "flow_id": str(uuid4()),
        "field_mappings": {},
        "target_mappings": {},
    }
    config.update(overrides)
    return config


@pytest.mark.asyncio
async def test_run_flow_fire_and_forget_returns_child_metadata(monkeypatch):
    child_run_id = str(uuid4())
    captured_payload = {}

    async def fake_create(payload):
        captured_payload.update(payload)
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    services = FakeHandlerServices()
    services.create_child_run = fake_create

    child_flow_id = str(uuid4())
    result = await RunFlowHandler().execute(
        _ctx(
            _config(
                flow_id=child_flow_id,
                version=3,
                wait_for_completion=False,
                field_mappings={
                    "hostname": {"mode": "literal", "value": "leaf-1"},
                    "ticket": {"mode": "template", "value": "{{ inputs.ticket }}"},
                    "site": {"mode": "default"},
                },
                target_mappings={
                    "device": {"mode": "parent_role", "parent_role_id": "parent_device"},
                    "child_default_device": {"mode": "child_default"},
                    "none_device": {"mode": "none"},
                },
            ),
            services,
        )
    )

    assert result.success is True
    assert result.output["child_run_id"] == child_run_id
    assert result.output["waited"] is False
    assert captured_payload["flow_id"] == child_flow_id
    assert captured_payload["version"] == 3
    assert captured_payload["params"] == {
        "hostname": "leaf-1",
        "ticket": "{{ inputs.ticket }}",
    }
    assert captured_payload["related_targets"]["device"]
    assert "child_default_device" not in captured_payload["related_targets"]
    assert "none_device" not in captured_payload["related_targets"]


@pytest.mark.asyncio
async def test_run_flow_rejects_old_input_mappings():
    result = await RunFlowHandler().execute(
        _ctx(
            {
                "flow_id": str(uuid4()),
                "input_mappings": {"hostname": "leaf-1"},
                "target_mappings": {},
            }
        )
    )

    assert result.success is False
    assert result.summary == "Nested flow configuration error"
    assert "input_mappings is no longer supported" in str(result.error)


@pytest.mark.asyncio
async def test_run_flow_rejects_old_string_target_mappings():
    result = await RunFlowHandler().execute(
        _ctx(
            {
                "flow_id": str(uuid4()),
                "field_mappings": {},
                "target_mappings": {"device": "parent_device"},
            }
        )
    )

    assert result.success is False
    assert result.summary == "Nested flow configuration error"
    assert "target_mappings.device must be an object" in str(result.error)


@pytest.mark.asyncio
async def test_run_flow_rejects_missing_mapping_objects():
    result = await RunFlowHandler().execute(
        _ctx(
            {
                "flow_id": str(uuid4()),
                "wait_for_completion": False,
            }
        )
    )

    assert result.success is False
    assert "field_mappings is required" in str(result.error)
    assert "target_mappings is required" in str(result.error)


@pytest.mark.asyncio
async def test_run_flow_omits_version_for_latest_child_flow(monkeypatch):
    child_run_id = str(uuid4())
    captured_payload = {}

    async def fake_create(payload):
        captured_payload.update(payload)
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    services = FakeHandlerServices()
    services.create_child_run = fake_create

    child_flow_id = str(uuid4())
    result = await RunFlowHandler().execute(
        _ctx(
            _config(
                flow_id=child_flow_id,
                wait_for_completion=False,
            ),
            services,
        )
    )

    assert result.success is True
    assert captured_payload["flow_id"] == child_flow_id
    assert "version" not in captured_payload


@pytest.mark.asyncio
async def test_run_flow_defaults_child_run_name_from_parent_run_name(monkeypatch):
    child_run_id = str(uuid4())
    captured_payload = {}

    async def fake_create(payload):
        captured_payload.update(payload)
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    services = FakeHandlerServices()
    services.create_child_run = fake_create
    monkeypatch.setattr("hegemony_steps_flow.run.secrets.token_hex", lambda _size: "abc123")

    result = await RunFlowHandler().execute(
        _ctx(
            _config(
                wait_for_completion=False,
            ),
            services,
        )
    )

    assert result.success is True
    assert captured_payload["name"] == "parent-run_abc123"


@pytest.mark.asyncio
async def test_run_flow_wait_success_returns_child_outputs(monkeypatch):
    child_run_id = str(uuid4())

    async def fake_create(payload):
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    async def fake_fetch_run(run_id):
        return {"id": run_id, "status": "SUCCESS"}

    async def fake_fetch_outputs(run_id):
        return {"run_id": run_id, "status": "SUCCESS", "outputs": {"ticket_id": "INC-42"}}

    services = FakeHandlerServices()
    services.create_child_run = fake_create
    services.fetch_run = fake_fetch_run
    services.fetch_run_outputs = fake_fetch_outputs

    result = await RunFlowHandler().execute(
        _ctx(_config(version=1, wait_for_completion=True), services)
    )

    assert result.success is True
    assert result.output["child_status"] == "SUCCESS"
    assert result.output["outputs"] == {"ticket_id": "INC-42"}


@pytest.mark.asyncio
async def test_run_flow_wait_failure_propagates_child_status(monkeypatch):
    child_run_id = str(uuid4())

    async def fake_create(payload):
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    async def fake_fetch_run(run_id):
        return {"id": run_id, "status": "FAILED", "error_message": "child exploded"}

    services = FakeHandlerServices()
    services.create_child_run = fake_create
    services.fetch_run = fake_fetch_run

    result = await RunFlowHandler().execute(
        _ctx(_config(version=1, wait_for_completion=True), services)
    )

    assert result.success is False
    assert result.output["child_status"] == "FAILED"
    assert result.error == "child exploded"


@pytest.mark.asyncio
async def test_run_flow_fails_when_child_create_response_has_no_run_id(monkeypatch):
    async def fake_create(payload):
        return {"workflow_id": str(uuid4())}

    services = FakeHandlerServices()
    services.create_child_run = fake_create

    result = await RunFlowHandler().execute(
        _ctx(_config(version=1, wait_for_completion=False), services)
    )

    assert result.success is False
    assert result.summary == "Failed to start child flow"
    assert result.error == "Child run creation response missing run_id"


@pytest.mark.asyncio
async def test_run_flow_preserves_cancellation_when_child_cancel_fails(monkeypatch):
    child_run_id = str(uuid4())
    cancel_calls: list[str] = []

    async def fake_create(payload):
        return {"run_id": child_run_id, "workflow_id": child_run_id}

    async def fake_fetch_run(run_id):
        raise asyncio.CancelledError()

    async def fake_cancel(run_id):
        cancel_calls.append(run_id)
        raise RuntimeError("cancel failed")

    services = FakeHandlerServices()
    services.create_child_run = fake_create
    services.fetch_run = fake_fetch_run
    services.cancel_run = fake_cancel

    with pytest.raises(asyncio.CancelledError):
        await RunFlowHandler().execute(_ctx(_config(version=1, wait_for_completion=True), services))

    assert cancel_calls == [child_run_id]
