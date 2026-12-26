# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Decision nodes in the graph runtime and engine.

A decision node waits for a person like an approval node. The person picks one
of its options, and the token leaves on that option's ``case:<id>`` outcome:
every offered option is a successful answer.
"""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run, StepRun
from apps.api.routers.internal import get_step_outputs_internal, update_step_run_internal
from apps.worker.flow_activities import (
    _build_expression_env,
    approval_prompt_defaults,
    build_approval_meta_json,
)
from apps.worker.flow_graph_runtime import (
    NODE_TYPE_DECISION,
    GraphRuntime,
    Token,
    TokenState,
    decision_outcomes,
)
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine.engine import GraphExecutionEngine, _outcome_completes_token
from apps.worker.graph_engine.state import GraphExecutionState
from packages.core.enums import RunStatus, StepStatus

OPTIONS = [{"id": "go", "label": "Go ahead"}, {"id": "wait", "label": "Wait"}]


def _decision_node(**overrides: Any) -> dict:
    node = {
        "id": "pick",
        "type": NODE_TYPE_DECISION,
        "name": "Pick",
        "handler": "control.decision",
        "options": OPTIONS,
    }
    node.update(overrides)
    return node


def _graph() -> dict:
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            _decision_node(),
            {"id": "upgrade", "type": "step", "name": "Upgrade", "handler": "x.y"},
            {"id": "later", "type": "terminal", "name": "Later", "terminal_status": "success"},
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "pick"},
            {"source": "pick", "source_outcome": "case:go", "target": "upgrade"},
            {"source": "pick", "source_outcome": "case:wait", "target": "later"},
            {"source": "upgrade", "source_outcome": "success", "target": "end"},
        ],
    }


class TestDecisionRuntime:
    def test_outcomes_are_one_per_option_then_expired_and_cancelled(self) -> None:
        assert decision_outcomes(_decision_node()) == [
            "case:go",
            "case:wait",
            "expired",
            "cancelled",
        ]
        runtime = GraphRuntime.compile(_graph())
        node = runtime.get_node("pick")
        assert node is not None
        assert runtime.node_outcomes(node) == decision_outcomes(node)

    def test_routing_follows_the_option_edges(self) -> None:
        runtime = GraphRuntime.compile(_graph())
        assert runtime.get_next_nodes("pick", "case:go") == ["upgrade"]
        assert runtime.get_next_nodes("pick", "case:wait") == ["later"]

    def test_a_decision_fires_once_whatever_its_trigger_limit(self) -> None:
        graph = _graph()
        graph["nodes"][1]["trigger_limit"] = 0
        assert GraphRuntime.compile(graph).get_trigger_limit("pick") == 1

    def test_every_option_completes_the_token(self) -> None:
        assert _outcome_completes_token("case:go")


class TestDecisionRequest:
    def test_meta_json_keeps_the_options_offered(self) -> None:
        meta = build_approval_meta_json("Pick", None, {}, OPTIONS)
        assert meta["options"] == OPTIONS
        assert "options" not in build_approval_meta_json("Gate", None, {})

    def test_default_prompt_asks_for_a_choice(self) -> None:
        title, message = approval_prompt_defaults({"name": "Pick", "options": OPTIONS})
        assert title == "Decision required: Pick"
        assert "choose" in message
        title, _ = approval_prompt_defaults({"name": "Gate"})
        assert title == "Approval required: Gate"


class _Host:
    """The FlowExecutionWorkflow surface _process_approval_decisions reads."""

    def __init__(self) -> None:
        self._is_paused = False
        self._pending_approval_id: str | None = None
        self._approval_decision: dict | None = None
        self._parallel_approval_decisions: dict[str, dict] = {}


@pytest.fixture
def activities(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple]]:
    recorded: list[tuple[str, tuple]] = []

    async def fake_execute_activity(activity, *args, **kwargs):
        recorded.append((getattr(activity, "__name__", str(activity)), kwargs.get("args", args)))
        return SimpleNamespace(notification=None)

    quiet = SimpleNamespace(
        debug=lambda *a, **k: None,
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    base = "apps.worker.graph_engine.engine.workflow"
    monkeypatch.setattr(f"{base}.execute_activity", fake_execute_activity)
    monkeypatch.setattr(f"{base}.logger", quiet)
    return recorded


def _engine(host: _Host) -> GraphExecutionEngine:
    return GraphExecutionEngine(
        wf=host,  # type: ignore[arg-type]
        runtime=GraphRuntime.compile(_graph()),
        flow_input=FlowInput(
            run_id="run-1", flow_name="Pick", target_devices_by_role={}, params={}, graph={}
        ),
    )


def _pending(state: GraphExecutionState) -> Token:
    token = Token(id="tok-1", current_node_id="pick")
    step = {
        "step_id": "pick",
        "step_run_id": "sr-1",
        "name": "Pick",
        "tags": {},
        "options": OPTIONS,
    }
    state.pending_approval_branches["appr-1"] = (step, token, None)
    return token


class TestDecisionEngine:
    @pytest.mark.asyncio
    async def test_choice_succeeds_the_step_and_follows_the_option(
        self, activities: list[tuple[str, tuple]]
    ) -> None:
        host = _Host()
        engine = _engine(host)
        state = GraphExecutionState()
        token = _pending(state)
        host._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "choose",
            "option": "wait",
            "option_label": "Wait",
            "actor": "alice",
            "comment": "after the freeze",
        }

        await engine._process_approval_decisions(state)

        assert state.pending_approval_branches == {}
        assert [node_id for node_id, _tok in state.ready_queue] == ["later"]
        assert token.state == TokenState.COMPLETED
        assert token.result == {"outcome": "case:wait", "node_id": "pick"}
        step_update = next(args for name, args in activities if name == "update_step_status")
        assert step_update[1] == "SUCCESS"
        assert step_update[3] == {
            "summary": "'Wait' chosen by alice",
            "output": {
                "decision": "decided",
                "option": "wait",
                "label": "Wait",
                "actor": "alice",
                "comment": "after the freeze",
            },
        }

    @pytest.mark.asyncio
    async def test_an_option_not_offered_fails_the_step_and_routes_nowhere(
        self, activities: list[tuple[str, tuple]]
    ) -> None:
        host = _Host()
        engine = _engine(host)
        state = GraphExecutionState()
        token = _pending(state)
        host._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "choose",
            "option": "ghost",
            "actor": "alice",
        }

        await engine._process_approval_decisions(state)

        assert list(state.ready_queue) == []
        assert token.state == TokenState.FAILED
        assert token.result == {"outcome": "cancelled", "node_id": "pick"}
        step_update = next(args for name, args in activities if name == "update_step_status")
        assert step_update[1] == "FAILED"

    @pytest.mark.asyncio
    async def test_blocking_decision_returns_the_option_outcome(self) -> None:
        host = _Host()

        async def _execute_approval_step(step, flow_input, **_kwargs):
            return {"success": True, "outcome": "case:go"}

        host._execute_approval_step = _execute_approval_step  # type: ignore[attr-defined]
        engine = _engine(host)
        assert (
            await engine._execute_approval(GraphExecutionState(), {"step_id": "pick"}) == "case:go"
        )


class TestBlockingDecision:
    """The blocking path, where the workflow itself waits for the person."""

    def _setup(self, monkeypatch: pytest.MonkeyPatch, wf, early_signal: dict | None = None):
        from apps.worker import flow_workflow as module
        from apps.worker.flow_activities import ApprovalOutput

        calls: list[tuple[str, list]] = []

        async def fake_execute_activity(activity, *pos, args=None, **kwargs):
            name = getattr(activity, "__name__", str(activity))
            calls.append((name, args if args is not None else list(pos)))
            if activity is module.create_approval_request:
                if early_signal is not None:
                    # The person decides while the request is still being created.
                    await wf.approval_decision(early_signal)
                return ApprovalOutput(approval_id="appr-1", status="PENDING", title="Pick")
            return SimpleNamespace(notification=None)

        waits: list[bool] = []

        async def fake_wait_condition(condition, timeout=None):
            waits.append(condition())
            if not condition():
                raise TimeoutError

        quiet = SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )
        monkeypatch.setattr(module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(module.workflow, "wait_condition", fake_wait_condition)
        monkeypatch.setattr(module.workflow, "patched", lambda _id: True)
        monkeypatch.setattr(module.workflow, "logger", quiet)
        return module, calls, waits

    def _step(self) -> dict:
        return {
            "step_id": "pick",
            "step_run_id": "sr-1",
            "name": "Pick",
            "tags": {},
            "handler": "control.decision",
            "config": {},
            "params": {},
            "options": OPTIONS,
        }

    def _flow_input(self) -> FlowInput:
        return FlowInput(
            run_id="run-1", flow_name="Pick", target_devices_by_role={}, params={}, graph={}
        )

    @pytest.mark.asyncio
    async def test_a_decision_made_during_request_creation_is_not_lost(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.worker import flow_workflow as module

        wf = module.FlowExecutionWorkflow()
        early = {"approval_id": "appr-1", "decision": "choose", "option": "wait", "actor": "bob"}
        _module, calls, waits = self._setup(monkeypatch, wf, early_signal=early)

        result = await wf._execute_approval_step(self._step(), self._flow_input())

        assert waits == [True]
        assert result == {"success": True, "outcome": "case:wait"}
        assert wf._parallel_approval_decisions == {}
        step_updates = [a for name, a in calls if name == "update_step_status"]
        assert step_updates[-1][1] == "SUCCESS"
        assert step_updates[-1][3]["output"]["option"] == "wait"

    @pytest.mark.asyncio
    async def test_the_request_is_created_as_a_decision(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.worker import flow_workflow as module

        wf = module.FlowExecutionWorkflow()
        _module, calls, _waits = self._setup(
            monkeypatch,
            wf,
            early_signal={"approval_id": "appr-1", "decision": "choose", "option": "go"},
        )

        await wf._execute_approval_step(self._step(), self._flow_input())

        request = next(a[0] for name, a in calls if name == "create_approval_request")
        assert request.kind == "decision"
        assert request.meta_json["options"] == OPTIONS
        assert request.title == "Decision required: Pick"


class TestDecisionOutputReachesLaterSteps:
    """``steps.<id>.output.option`` after a decision, as docs/guides/approvals.md promises.

    Runs the decision in the engine, stores what the worker sends through the
    API's step-run update, reads it back from the step-outputs endpoint and
    evaluates the expression a Set Variables node would.
    """

    @pytest.mark.asyncio
    async def test_later_steps_read_the_choice(
        self,
        activities: list[tuple[str, tuple]],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The choice the worker stores comes back as ``steps.pick.output.*``."""
        flow = FlowDefinition(
            id=uuid4(), name="Pick", definition_json={"graph": _graph()}, version=1
        )
        run = Run(
            id=uuid4(),
            name="pick-run",
            flow_id=flow.id,
            flow_version=1,
            flow_name="Pick",
            workflow_id=f"wf-{uuid4().hex[:8]}",
            status=RunStatus.WAITING_APPROVAL,
        )
        step_run = StepRun(
            id=uuid4(),
            run_id=run.id,
            step_id="pick",
            name="Pick",
            tags_json={},
            handler="control.decision",
            sequence=1,
            status=StepStatus.RUNNING,
        )
        db_session.add_all([flow, run, step_run])
        await db_session.commit()

        host = _Host()
        state = GraphExecutionState()
        _pending(state)
        host._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "choose",
            "option": "wait",
            "option_label": "Wait",
            "actor": "alice",
            "comment": "after the freeze",
        }
        await _engine(host)._process_approval_decisions(state)

        _sr_id, status, error, result_json = next(
            args for name, args in activities if name == "update_step_status"
        )
        await update_step_run_internal(
            step_run.id,
            {"status": status, "error": error, "result_json": result_json},
            db=db_session,
        )
        served = await get_step_outputs_internal(run.id, db=db_session)
        step_outputs = served.model_dump(mode="json")["step_outputs"]

        async def fake_fetch(_run_id: str) -> dict[str, Any]:
            return step_outputs

        async def no_variables(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

        monkeypatch.setattr("apps.worker.flow_activities._fetch_step_outputs", fake_fetch)
        monkeypatch.setattr("apps.worker.template_resolver._get_org_variables", no_variables)
        env = await _build_expression_env(
            run_id=str(run.id),
            resolved_inputs=None,
            run_vars=None,
            loop_frames=None,
            flow_name="Pick",
            run_name="pick-run",
        )

        def read(expr: str) -> Any:
            return env.from_string("{{ " + expr + " }}").render()

        assert read("steps.pick.output.option") == "wait"
        assert read("steps['pick'].output.label") == "Wait"
        assert read("steps.pick.output.actor") == "alice"
        assert read("steps.pick.output.comment") == "after the freeze"
        assert read("steps.pick.summary") == "'Wait' chosen by alice"
