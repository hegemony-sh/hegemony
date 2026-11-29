# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A ``general.sleep`` step stamps its timer's end for the run view's countdown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from apps.worker import flow_activities
from apps.worker.flow_activities import StepInput, _announce_sleep
from packages.core.enums import StepStatus


def _step_input() -> StepInput:
    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="sr-1",
        step_id="nap",
        name="Nap",
        handler="general.sleep",
        config={"duration_seconds": 300},
        params={},
        timeout_seconds=600,
        target_devices_by_role={},
        tags={"phase": "IMPLEMENTATION"},
    )


async def test_announce_sleep_stamps_deadline_and_emits_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses: list[tuple[Any, ...]] = []
    events: list[tuple[Any, ...]] = []

    async def _update(*args: Any) -> bool:
        statuses.append(args)
        return True

    async def _emit(*args: Any) -> bool:
        events.append(args)
        return True

    monkeypatch.setattr(flow_activities, "update_step_status", _update)
    monkeypatch.setattr(flow_activities, "emit_run_event", _emit)

    before = datetime.now(UTC)
    await _announce_sleep(_step_input(), 300, "Waiting for BGP")
    after = datetime.now(UTC)

    [(step_run_id, status, error, result)] = statuses
    assert (step_run_id, status, error) == ("sr-1", StepStatus.RUNNING.value, None)
    assert result["summary"] == "Waiting for BGP"
    output = result["output"]
    assert output["sleep_seconds"] == 300
    until = datetime.fromisoformat(output["waiting_until"])
    assert before + timedelta(seconds=300) <= until <= after + timedelta(seconds=300)

    [event] = events
    assert event[:5] == ("run-1", "sr-1", "nap", "IMPLEMENTATION", "log")
    assert event[5].startswith("Sleeping 300s, until ")
    assert event[6] == {"waiting_until": output["waiting_until"], "sleep_seconds": 300}


async def test_announce_sleep_failure_does_not_stop_the_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(*args: Any) -> bool:
        raise RuntimeError("platform API down")

    monkeypatch.setattr(flow_activities, "update_step_status", _boom)
    monkeypatch.setattr(flow_activities, "emit_run_event", _boom)

    await _announce_sleep(_step_input(), 5, "nap")
