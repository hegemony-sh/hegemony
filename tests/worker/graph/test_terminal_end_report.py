# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run that reaches a terminal reports which one, for its finished event.

The terminal rides two extra ``update_run_status`` arguments. Workers share
one task queue, so during an upgrade an older worker, whose activity takes no
such arguments, can take every attempt; the end is then reported without them
rather than lost.
"""

from types import SimpleNamespace

import pytest
from temporalio.exceptions import ActivityError, RetryState

from apps.worker.flow_graph_runtime import GraphRuntime
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine import engine as engine_mod
from apps.worker.graph_engine.engine import GraphExecutionEngine
from apps.worker.graph_engine.state import GraphExecutionState

_GRAPH = {
    "nodes": [
        {"id": "start", "type": "start", "name": "S"},
        {"id": "undo", "type": "terminal", "name": "Rolled back", "terminal_status": "failure"},
    ],
    "edges": [{"id": "e1", "source": "start", "source_outcome": "start", "target": "undo"}],
}


def _old_worker_rejection() -> ActivityError:
    # What an older worker's update_run_status raises on seven arguments.
    error = ActivityError(
        "Activity task failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="old-worker",
        activity_type="update_run_status",
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    error.__cause__ = TypeError("update_run_status() takes from 2 to 5 positional arguments")
    return error


class _Workflow:
    def __init__(self, rejections: int) -> None:
        self.rejections = rejections
        self.status_calls: list[list] = []
        self.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )

    async def execute_activity(self, activity_fn, *args, **kwargs):
        if getattr(activity_fn, "__name__", "") != "update_run_status":
            return True
        self.status_calls.append(list(kwargs["args"]))
        if self.rejections:
            self.rejections -= 1
            raise _old_worker_rejection()
        return SimpleNamespace(notification=None)

    async def _stop_monitors(self, run_id):
        """No-op stand-in for FlowExecutionWorkflow._stop_monitors."""

    async def _dispatch_notifications_if_needed(self, run_id, notification):
        """No-op stand-in for FlowExecutionWorkflow notification dispatch."""


async def _reach_terminal(monkeypatch, wf: _Workflow) -> dict:
    monkeypatch.setattr(engine_mod, "workflow", wf)
    flow_input = FlowInput(
        run_id="run-1", flow_name="flow", target_devices_by_role={}, params={}, graph={}
    )
    engine = GraphExecutionEngine(
        wf=wf,  # type: ignore[arg-type]
        runtime=GraphRuntime.compile(_GRAPH),
        flow_input=flow_input,
    )
    node = engine.runtime.get_node("undo")
    assert node is not None
    return await engine._handle_terminal_node(GraphExecutionState(), node, "undo")


@pytest.mark.asyncio
async def test_the_terminal_reached_is_reported_with_the_end(monkeypatch):
    wf = _Workflow(rejections=0)

    result = await _reach_terminal(monkeypatch, wf)

    assert result == {"success": False, "terminal_node": "undo"}
    assert wf.status_calls == [["run-1", "FAILED", None, None, False, "undo", "Rolled back"]]


@pytest.mark.asyncio
async def test_an_older_worker_refusing_the_terminal_still_gets_the_end_reported(monkeypatch):
    wf = _Workflow(rejections=1)

    result = await _reach_terminal(monkeypatch, wf)

    assert result == {"success": False, "terminal_node": "undo"}
    assert wf.status_calls == [
        ["run-1", "FAILED", None, None, False, "undo", "Rolled back"],
        ["run-1", "FAILED", None, None],
    ]
