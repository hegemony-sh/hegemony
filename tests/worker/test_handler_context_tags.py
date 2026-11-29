# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for handing a step's tags to handlers through ``HandlerContext``.

The step's tags are the whole of what the host tells a handler about how the
step was labelled: ``ctx.tags``, with ``phase`` and ``kind`` as ordinary keys
(hegemony-step-plugins#20). These run against the installed SDK, which is the
revision ``.github/plugin-pins.json`` names.
"""

import contextlib
import dataclasses
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.flow_activities import HandlerContext, StepInput, execute_step

STEP_TAGS = {"phase": "IMPLEMENTATION", "kind": "ACTION", "team": "netops"}


def _step_input(tags: dict[str, str] | None = None) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="step-001",
        name="Tagged step",
        tags=dict(STEP_TAGS if tags is None else tags),
        handler="fake.capture",
        config={},
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
    )


class _CapturingHandler:
    """Handler that records the context it was executed with."""

    raw_config_keys = frozenset()

    def __init__(self) -> None:
        self.ctx: Any = None

    async def execute(self, ctx):
        self.ctx = ctx
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


async def _run_step(handler: _CapturingHandler, step_input: StepInput):
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=({}, {})),
        ),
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
        return await execute_step(step_input)


@pytest.mark.asyncio
async def test_handler_receives_the_step_tags_as_an_independent_copy():
    """The handler gets the step's tags, and a handler that mutates the map it
    was given — the SDK calls it read-only, nothing enforces that — must not
    reach back into the StepInput the activity is still holding."""
    handler = _CapturingHandler()
    step_input = _step_input()

    result = await _run_step(handler, step_input)

    assert result.success is True
    assert handler.ctx.tags == STEP_TAGS
    assert handler.ctx.tags is not step_input.tags
    handler.ctx.tags["team"] = "changed"
    assert step_input.tags == STEP_TAGS


@pytest.mark.asyncio
async def test_a_step_without_tags_reaches_the_handler_with_an_empty_map():
    """No tags is an empty map, not a missing attribute: a handler reading
    ``ctx.tags.get("phase", "")`` gets "" without guarding for None."""
    handler = _CapturingHandler()

    result = await _run_step(handler, _step_input({}))

    assert result.success is True
    assert handler.ctx.tags == {}
    assert handler.ctx.tags.get("phase", "") == ""


def test_handler_context_declares_tags_and_neither_phase_nor_kind():
    """The contract the host builds against: one map, no fields of their own.

    If a future SDK revision brought either name back as a field, the activity
    would leave it at its default while the tag carried the real value, so the
    two would disagree. This fails first instead.
    """
    fields = {f.name for f in dataclasses.fields(HandlerContext)}

    assert "tags" in fields
    assert "phase" not in fields
    assert "kind" not in fields
