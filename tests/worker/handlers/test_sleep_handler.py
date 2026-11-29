# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the general.sleep handler."""

import pytest

from hegemony_steps_general.sleep import SleepHandler
from tests.conftest import make_handler_context


def _make_ctx(config):
    return make_handler_context(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="EXECUTE",
        kind="WAIT",
        config=config,
    )


@pytest.mark.asyncio
async def test_sleep_without_a_duration_sleeps_the_default(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("hegemony_steps_general.sleep.asyncio.sleep", fake_sleep)

    result = await SleepHandler().execute(_make_ctx({}))

    # The editor's and the reference's default, no longer a failure.
    assert result.success is True
    assert sleeps == [30]


@pytest.mark.asyncio
async def test_sleep_rejects_negative_duration():
    handler = SleepHandler()

    result = await handler.execute(_make_ctx({"duration_seconds": -5}))

    assert result.success is False
    assert result.summary == "Config validation failed"
    assert (result.error or "").startswith("Invalid general.sleep config: duration_seconds")


@pytest.mark.asyncio
async def test_sleep_succeeds_and_reports_evidence(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("hegemony_steps_general.sleep.asyncio.sleep", fake_sleep)
    handler = SleepHandler()

    # A step saved under the setting's earlier name, seconds.
    result = await handler.execute(_make_ctx({"seconds": 30}))

    assert result.success is True
    assert sleeps == [30]
    assert result.summary == "Sleeping for 30 seconds"
    assert result.metrics == {"sleep_seconds": 30}
    assert len(result.evidence) == 1
    assert result.evidence[0]["name"] == "sleep_completed"
    assert result.evidence[0]["content_json"]["seconds"] == 30


@pytest.mark.asyncio
async def test_sleep_uses_custom_message_as_summary(monkeypatch):
    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("hegemony_steps_general.sleep.asyncio.sleep", fake_sleep)
    handler = SleepHandler()

    result = await handler.execute(
        _make_ctx({"duration_seconds": 10, "message": "Waiting for reload"})
    )

    assert result.success is True
    assert result.summary == "Waiting for reload"
    assert result.evidence[0]["content_json"]["message"] == "Waiting for reload"
