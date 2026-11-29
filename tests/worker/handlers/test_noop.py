# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the general.noop handler."""

import pytest

from hegemony_steps_general.noop import NoOpHandler
from packages.core.enums import StepKind
from tests.conftest import make_handler_context


def _make_ctx(config=None):
    return make_handler_context(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="EXECUTE",
        kind="ACTION",
        config=config or {},
    )


@pytest.mark.asyncio
async def test_noop_succeeds_without_config():
    handler = NoOpHandler()

    result = await handler.execute(_make_ctx())

    assert result.success is True
    assert result.summary == "No-op completed"
    assert result.metrics == {"delay_seconds": 0}


@pytest.mark.asyncio
async def test_noop_sleeps_for_configured_delay(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("hegemony_steps_general.noop.asyncio.sleep", fake_sleep)
    handler = NoOpHandler()

    result = await handler.execute(_make_ctx({"delay_seconds": 3}))

    assert result.success is True
    assert sleeps == [3]
    assert result.metrics == {"delay_seconds": 3}


def test_noop_supports_all_step_kinds():
    assert set(NoOpHandler.supported_kinds) == {
        StepKind.CHECK,
        StepKind.ACTION,
        StepKind.WAIT,
        StepKind.EXECUTE,
    }
