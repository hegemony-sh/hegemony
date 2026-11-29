# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the ``template_errors`` hook the worker asks before rendering a step.

A handler may refuse templates that would be unsafe once rendered (for
``shell.execute``, a value spliced unquoted into a command line). The worker
asks on every run with the step's config as written, so a definition that
reached the database without validation is held to the same rule. These use
stand-in handlers, so they do not depend on which plugin revision is pinned.
"""

import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.api.routers.flows.lifecycle import _step_handler_config_errors
from apps.worker.flow_activities import StepInput, execute_step

UNQUOTED = "systemctl restart {{ inputs.service }}"


def _step_input(config: dict[str, Any]) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="step-001",
        name="Templated step",
        handler="fake.templated",
        config=config,
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
    )


class _Handler:
    """Refuses unquoted values in ``commands``; records what it was asked."""

    raw_config_keys = frozenset()

    def __init__(self) -> None:
        self.checked: list[dict[str, Any]] = []
        self.executed = False

    def template_errors(self, config: dict[str, Any]) -> list[str]:
        self.checked.append(config)
        if any("| quote" not in command for command in config.get("commands", [])):
            return ["commands line 1: a {{ }} value must end with | quote"]
        return []

    async def execute(self, ctx):
        self.executed = True
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


class _NoHookHandler(_Handler):
    """A handler built against an SDK without the hook."""

    template_errors = None


class _BrokenHookHandler(_Handler):
    def template_errors(self, config: dict[str, Any]) -> list[str]:
        raise RuntimeError("boom")


async def _run_step(handler: Any, step_input: StepInput, resolve: AsyncMock):
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch("apps.worker.template_resolver.resolve_step_templates", new=resolve),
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
async def test_refused_templates_fail_the_step_before_anything_renders():
    handler = _Handler()
    resolve = AsyncMock(return_value=({}, {}))

    result = await _run_step(handler, _step_input({"commands": [UNQUOTED]}), resolve)

    assert result.success is False
    assert result.summary == "Step template refused"
    assert "must end with | quote" in (result.error or "")
    # Asked with the config as written, and nothing was rendered or executed.
    assert handler.checked == [{"commands": [UNQUOTED]}]
    resolve.assert_not_awaited()
    assert handler.executed is False


@pytest.mark.asyncio
async def test_accepted_templates_run_as_before():
    handler = _Handler()
    quoted = "systemctl restart {{ inputs.service | quote }}"
    resolve = AsyncMock(return_value=({"commands": ["systemctl restart nginx"]}, {}))

    result = await _run_step(handler, _step_input({"commands": [quoted]}), resolve)

    assert result.success is True, result.error
    assert handler.checked == [{"commands": [quoted]}]
    resolve.assert_awaited_once()
    assert handler.executed is True


@pytest.mark.asyncio
async def test_a_handler_without_the_hook_is_not_checked():
    handler = _NoHookHandler()
    resolve = AsyncMock(return_value=({}, {}))

    result = await _run_step(handler, _step_input({"commands": [UNQUOTED]}), resolve)

    assert result.success is True, result.error
    assert handler.executed is True


@pytest.mark.asyncio
async def test_a_hook_that_raises_refuses_the_step():
    """Fail closed: a check that could not run is not a check that passed."""
    handler = _BrokenHookHandler()
    resolve = AsyncMock(return_value=({}, {}))

    result = await _run_step(handler, _step_input({"commands": [UNQUOTED]}), resolve)

    assert result.success is False
    assert result.error == "the handler could not check the step's templates"
    resolve.assert_not_awaited()
    assert handler.executed is False


def test_flow_validation_reports_refused_templates(monkeypatch: pytest.MonkeyPatch):
    class _Validated(_Handler):
        def validate_config(self, config: dict[str, Any]) -> list[str]:
            return []

    monkeypatch.setattr(
        "apps.api.routers.flows.lifecycle.step_handler_registry.build_handler",
        lambda handler_id: _Validated(),
    )
    monkeypatch.setattr(
        "apps.api.routers.flows.lifecycle._dynamic_option_errors", lambda handler, merged: []
    )

    errors = _step_handler_config_errors(
        "n1", "fake.templated", {"params": {"commands": [UNQUOTED]}}
    )

    assert errors == ["Node 'n1': commands line 1: a {{ }} value must end with | quote"]


def test_flow_validation_reports_a_hook_that_raises(monkeypatch: pytest.MonkeyPatch):
    class _Validated(_BrokenHookHandler):
        def validate_config(self, config: dict[str, Any]) -> list[str]:
            return []

    monkeypatch.setattr(
        "apps.api.routers.flows.lifecycle.step_handler_registry.build_handler",
        lambda handler_id: _Validated(),
    )
    monkeypatch.setattr(
        "apps.api.routers.flows.lifecycle._dynamic_option_errors", lambda handler, merged: []
    )

    errors = _step_handler_config_errors(
        "n1", "fake.templated", {"params": {"commands": [UNQUOTED]}}
    )

    assert errors == ["Node 'n1': the handler could not check the step's templates"]
