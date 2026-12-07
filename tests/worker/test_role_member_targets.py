# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for ``role_member`` target selectors on the worker.

A ``role_member`` selector narrows a role bound by the run form to the devices
its ``device`` value names, rendered just before the step runs (for example
``{{ loop.item }}`` in a for-each loop). The step must never reach a device
outside the role.
"""

import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.flow_activities import StepInput, execute_step
from packages.core.templates import TemplateResolver

SWITCHES = [
    {"id": "11111111-0000-0000-0000-000000000001", "name": "nx-01"},
    {"id": "11111111-0000-0000-0000-000000000002", "name": "nx-02"},
    {"id": "11111111-0000-0000-0000-000000000003", "name": "nx-03"},
]
PEERS = [{"id": "22222222-0000-0000-0000-000000000001", "name": "core-01"}]


def _step_input(device: str, *, item: Any = None, extra_selectors=None) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="change",
        name="Change one switch",
        tags={},
        handler="fake.capture",
        config={},
        params={},
        timeout_seconds=300,
        target_devices_by_role={"switches": list(SWITCHES), "peers": list(PEERS)},
        target_roles=[],
        target_selectors=[
            {"type": "role_member", "role": "switches", "device": device},
            *(extra_selectors or []),
        ],
        loop_frames=[{"loop_id": "each_switch", "index": 1, "item": item}],
    )


class _CapturingHandler:
    raw_config_keys = frozenset()

    def __init__(self) -> None:
        self.ctx: Any = None

    async def execute(self, ctx):
        self.ctx = ctx
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


async def _fake_get_template_resolver(**_kwargs):
    return TemplateResolver(backends={})


async def _run_step(handler: _CapturingHandler, step_input: StepInput):
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    progress = MagicMock(status_code=201)
    client = MagicMock()
    client.post = AsyncMock(return_value=progress)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.get_template_resolver",
            new=_fake_get_template_resolver,
        ),
        patch("apps.worker.flow_activities._get_http_client", return_value=client),
        patch(
            "apps.worker.flow_activities._emit_step_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._emit_worker_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._read_step_egress_baseline",
            new=AsyncMock(return_value={}),
        ),
        patch("apps.worker.flow_activities.activity", fake_activity),
        patch(
            "apps.worker.flow_activities.bind_log_context",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "apps.worker.flow_activities.tracer.start_as_current_span",
            return_value=contextlib.nullcontext(MagicMock()),
        ),
    ):
        result = await execute_step(step_input)
    return result, client


@pytest.mark.asyncio
async def test_loop_item_narrows_the_role_to_that_device():
    handler = _CapturingHandler()

    result, client = await _run_step(handler, _step_input("{{ loop.item }}", item="nx-02"))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-02"]
    # Other roles reach the handler untouched; the narrowed role is a copy.
    assert handler.ctx.target_devices_by_role["peers"] == PEERS
    assert handler.ctx.target_roles == ["switches"]
    messages = [call.kwargs["json"]["message"] for call in client.post.await_args_list]
    assert "Targets of role 'switches' for this run: nx-02" in messages


@pytest.mark.asyncio
async def test_a_device_record_or_a_list_picks_by_id_in_role_order():
    handler = _CapturingHandler()
    value = "{{ [targets.switches[2], targets.switches[0].id] }}"

    result, _ = await _run_step(handler, _step_input(value))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-01", "nx-03"]


@pytest.mark.asyncio
async def test_a_device_outside_the_role_fails_before_the_handler_runs():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ loop.item }}", item="core-01"))

    assert result.success is False
    assert result.summary == "Target role 'switches' has no device core-01"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_an_empty_value_fails_the_step():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ loop.item }}", item=[]))

    assert result.success is False
    assert "names no device" in result.summary
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_an_undefined_value_fails_the_step():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ run.vars.missing }}"))

    assert result.success is False
    assert result.summary == "Target role 'switches': the device value is undefined"
    assert handler.ctx is None
